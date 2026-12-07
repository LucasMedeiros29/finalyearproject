import time
import threading
import requests
import cv2
import numpy as np
from ultralytics import YOLO
from pymodbus.client import ModbusTcpClient

# CONFIGURACOES PRINCIPAIS

PLC_IP = "10.236.29.136"
PLC_PORT = 502

# %QX0.5 -> coil 5
COIL_PEDESTRIAN = 5

# %QX0.6 -> heartbeat
COIL_HEARTBEAT = 6

# %QX0.7 -> status da câmera
COIL_CAMERA_STATUS = 7

STREAM_URL = "http://10.236.29.32/stream"

MODEL_PATH = "yolov8n.pt"
CONF_THRES = 0.30
YOLO_IMGSZ = 416

COCO_PERSON = 0

ON_FRAMES_REQUIRED = 3
OFF_FRAMES_REQUIRED = 6

PLC_WRITE_PERIOD = 0.10

FRAME_W = 640
FRAME_H = 360
APPLY_VERTICAL_FLIP = True
APPLY_CONTRAST_BRIGHTNESS = True
ALPHA_CONTRAST = 1.08
BETA_BRIGHTNESS = 6

HTTP_TIMEOUT = (3, 5)
JPEG_START = b"\xff\xd8"
JPEG_END = b"\xff\xd9"


def connect_plc() -> ModbusTcpClient:
    client = ModbusTcpClient(PLC_IP, port=PLC_PORT)
    client.connect()
    return client


def safe_write_coil(client: ModbusTcpClient, address: int, value: bool) -> bool:
    try:
        rr = client.write_coil(address, value)
        return not rr.isError()
    except Exception as e:
        print(f"Erro ao escrever coil {address}: {e}")
        return False


class MjpegStreamReader:
    def __init__(self, url: str):
        self.url = url
        self.latest_frame = None
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.connected = False

    def start(self):
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._reader_loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2)

    def get_latest_frame(self):
        with self.lock:
            if self.latest_frame is None:
                return None
            return self.latest_frame.copy()

    def _reader_loop(self):
        while not self.stop_event.is_set():
            try:
                self.connected = False
                with requests.get(self.url, stream=True, timeout=HTTP_TIMEOUT) as r:
                    r.raise_for_status()
                    self.connected = True

                    buffer = b""
                    for chunk in r.iter_content(chunk_size=4096):
                        if self.stop_event.is_set():
                            break
                        if not chunk:
                            continue

                        buffer += chunk

                        while True:
                            start = buffer.find(JPEG_START)
                            end = buffer.find(JPEG_END)

                            if start != -1 and end != -1 and end > start:
                                jpg = buffer[start:end + 2]
                                buffer = buffer[end + 2:]

                                np_arr = np.frombuffer(jpg, dtype=np.uint8)
                                frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

                                if frame is not None:
                                    with self.lock:
                                        self.latest_frame = frame
                            else:
                                if len(buffer) > 2_000_000:
                                    buffer = buffer[-200_000:]
                                break

            except Exception as e:
                self.connected = False
                print(f"Stream desconectado/reconectando: {e}")
                time.sleep(1.0)


def preprocess_frame(frame):
    if APPLY_VERTICAL_FLIP:
        frame = cv2.flip(frame, 0)

    frame = cv2.resize(frame, (FRAME_W, FRAME_H), interpolation=cv2.INTER_LINEAR)

    if APPLY_CONTRAST_BRIGHTNESS:
        frame = cv2.convertScaleAbs(frame, alpha=ALPHA_CONTRAST, beta=BETA_BRIGHTNESS)

    return frame


def main():
    model = YOLO(MODEL_PATH)
    stream = MjpegStreamReader(STREAM_URL)
    stream.start()

    plc = connect_plc()
    plc_ok = plc.connected

    last_plc_write = 0.0

    heartbeat = False

    pedestrian_state = False
    on_count = 0
    off_count = 0

    last_fps_time = time.time()
    frame_counter = 0
    fps = 0.0

    print("Rodando. Pressione 'q' para sair.")

    try:
        while True:
            frame = stream.get_latest_frame()

            if frame is None:
                cv2.waitKey(1)
                time.sleep(0.01)
                continue

            frame = preprocess_frame(frame)

            results = model.predict(
                frame,
                conf=CONF_THRES,
                imgsz=YOLO_IMGSZ,
                classes=[COCO_PERSON],
                verbose=False,
                device="cpu"
            )

            person_detected = False

            r0 = results[0]
            if r0.boxes is not None and len(r0.boxes) > 0:
                boxes = r0.boxes
                cls_list = boxes.cls.tolist()
                conf_list = boxes.conf.tolist()
                xyxy_list = boxes.xyxy.tolist()

                for cls_id, conf, xyxy in zip(cls_list, conf_list, xyxy_list):
                    cls_id = int(cls_id)
                    x1, y1, x2, y2 = map(int, xyxy)

                    if cls_id == COCO_PERSON:
                        person_detected = True
                        label = f"person {conf:.2f}"
                        cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 255, 0), 2)
                        cv2.putText(
                            frame,
                            label,
                            (x1, max(20, y1 - 8)),
                            cv2.FONT_HERSHEY_SIMPLEX,
                            0.6,
                            (0, 255, 0),
                            2
                        )

            if person_detected:
                on_count += 1
                off_count = 0
            else:
                off_count += 1
                on_count = 0

            prev_state = pedestrian_state

            if not pedestrian_state and on_count >= ON_FRAMES_REQUIRED:
                pedestrian_state = True
            elif pedestrian_state and off_count >= OFF_FRAMES_REQUIRED:
                pedestrian_state = False

            if pedestrian_state != prev_state:
                print(f"[MUDOU] pedestrian_state = {pedestrian_state}")

            now = time.time()
            if now - last_plc_write >= PLC_WRITE_PERIOD:
                last_plc_write = now

                if not plc_ok:
                    try:
                        plc.close()
                    except Exception:
                        pass
                    plc = connect_plc()
                    plc_ok = plc.connected

                if plc_ok:

                    # alterna heartbeat
                    heartbeat = not heartbeat

                    # status da câmera
                    camera_status = stream.connected

                    ok1 = safe_write_coil(
                        plc,
                        COIL_PEDESTRIAN,
                        pedestrian_state
                    )

                    ok2 = safe_write_coil(
                        plc,
                        COIL_HEARTBEAT,
                        heartbeat
                    )

                    ok3 = safe_write_coil(
                        plc,
                        COIL_CAMERA_STATUS,
                        camera_status
                    )

                    plc_ok = ok1 and ok2 and ok3

                    print(
                        f"[PLC] "
                        f"PED={pedestrian_state} "
                        f"HB={heartbeat} "
                        f"CAM={camera_status}"
                    )

            frame_counter += 1
            if now - last_fps_time >= 1.0:
                fps = frame_counter / (now - last_fps_time)
                frame_counter = 0
                last_fps_time = now

            status1 = f"Pedestre detectado: {person_detected}"
            status2 = f"SINAL PED: {pedestrian_state}"
            status3 = f"on={on_count} off={off_count}"
            status4 = f"PLC: {'OK' if plc_ok else 'OFF'}"
            status5 = f"CAMERA: {'OK' if stream.connected else 'OFF'}"
            status6 = f"HB: {heartbeat}"
            status7 = f"FPS: {fps:.1f}"

            y = 25
            for s in [
                status1,
                status2,
                status3,
                status4,
                status5,
                status6,
                status7
            ]:
                cv2.putText(frame, s, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 2)
                y += 26

            cv2.imshow("TG - YOLO + OpenPLC (Pessoa)", frame)

            if cv2.waitKey(1) & 0xFF == ord('q'):
                break

    finally:
        stream.stop()
        cv2.destroyAllWindows()
        try:
            plc.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()