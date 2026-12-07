"""
Sistema de Controle Autônomo do RAS (robô tri-omni)
- Câmera RGB USB Logitech C270 (frontal)
- LiDAR 2D (RPLIDAR ou LD06/LD19) para obstáculos ao redor do robô
- Intel RealSense D435: imagem + profundidade
- Modo --sim: robô, Arduino, câmera e LiDAR simulados para testar sem hardware

Uso:
  python3 robot_autonomous_control.py            # hardware real (detecção automática)
  python3 robot_autonomous_control.py --sim      # tudo simulado
  python3 robot_autonomous_control.py --help     # todas as opções
"""

import argparse
import asyncio
import base64
import json
import math
import signal
import time
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import serial
import serial.tools.list_ports
import websockets
from scipy.spatial import distance

import kinematics
import person_follow
import sensors

SIM_PORT = 'SIM'

# Comandos de voz (assistente José em voz/ ou o microfone do navegador): direção e por quantos segundos.
# O Arduino não para sozinho, então cada comando é um movimento curto que termina com 'stop'.
# Os tempos de giro dependem da velocidade e do piso: calibre no robô real.
VOICE_SPEED = kinematics.BASE_LEVEL  # nível de velocidade dos comandos de voz (60 = o padrão)
# Velocidade padrão do modo autônomo (o slider do painel e o celular começam nela)
AUTONOMOUS_SPEED = 60
VOICE_MOVES = {
    'frente': ('forward', 1.5),
    'tras': ('backward', 1.5),
    'direita': ('right', 1.5),
    'esquerda': ('left', 1.5),
    'meia_volta': ('rotate_right', 2.0),
    'volta_completa': ('rotate_right', 4.0),
    'gira': ('rotate_right', 4.0),  # "José, gira": uma volta no lugar (calibre no robô real)
}
# Dois reconhecedores ouvem a mesma frase (Vosk no José e o Chrome do painel): vale o primeiro que chegar,
# o outro, dentro desta janela, é ignorado (senão o robô andaria duas vezes). 'parar' nunca é ignorado.
VOICE_DEDUP_S = 1.5
# O que o modo "leve" (celular) não recebe do sensor_data: imagens e nuvem de pontos
LITE_DROPPED_KEYS = ('camera_image', 'realsense_image', 'lidar_scan', 'follow_image')

# Freio suave ("ABS"): ao terminar um movimento ou trocar de direção, em BRAKE_S segundos a velocidade cai
# para BRAKE_FACTOR (metade) e só então o robô para. Parada de emergência (PARAR, "pare", celular sem sinal) corta na hora.
BRAKE_S = 1.0
BRAKE_FACTOR = 0.5
BRAKE_STEP_S = 0.1
# Na TROCA DE DIREÇÃO a freada é bem mais curta e proporcional à velocidade: DIRECTION_BRAKE_S é o tempo para o
# motor mais exigido em PWM 100; em PWM 50 leva a metade. (Soltar o botão e fim de comando seguem com BRAKE_S.)
DIRECTION_BRAKE_S = 0.4
DIRECTION_BRAKE_REF_PWM = 100
# Repetir o mesmo comando (botão segurado) não reescreve a serial; só reenvia depois deste tempo, para um
# Arduino que tenha reiniciado voltar a andar
REPEAT_REFRESH_S = 0.5

# Controle por toque (celular): o comando precisa ser renovado a cada < HOLD_TIMEOUT_S
HOLD_TIMEOUT_S = 0.6
# Reconhecidos, mas ainda sem comportamento no backend (só aparecem na interface)
VOICE_PENDING = {'lado_direito', 'lado_esquerdo'}
# Mensagens do processo do verpessoa (seguir pessoa) e das telas que mostram a pessoa: tratadas fora do process_command
FOLLOW_MESSAGES = ('follow_hello', 'follow_ready', 'follow_observation', 'follow_view')


class ObjectTracker:
    """Rastreia objetos detectados pela profundidade (RealSense)"""

    def __init__(self, max_disappeared=10, min_area=5000, max_distance=2.0, min_distance=0.5):
        self.next_object_id = 0
        self.objects = {}
        self.disappeared = {}
        self.centroids = {}
        self.max_disappeared = max_disappeared
        self.min_area = min_area
        self.max_distance = max_distance
        self.min_distance = min_distance
        self.frame_counter = 0
        self.stable_frames = 3
        self.candidate_objects = {}

    def detect_objects(self, depth_meters):
        """Detecta objetos usando dados de profundidade (metros)"""
        if depth_meters is None:
            return []

        valid_mask = (depth_meters > self.min_distance) & (depth_meters < self.max_distance)

        if not np.any(valid_mask):
            return []

        depth_normalized = ((depth_meters - self.min_distance) /
                            (self.max_distance - self.min_distance) * 255).clip(0, 255).astype(np.uint8)
        depth_normalized[~valid_mask] = 0

        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        depth_clean = cv2.morphologyEx(depth_normalized, cv2.MORPH_CLOSE, kernel)
        depth_clean = cv2.morphologyEx(depth_clean, cv2.MORPH_OPEN, kernel)

        _, binary = cv2.threshold(depth_clean, 30, 255, cv2.THRESH_BINARY)
        contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        detected = []
        for contour in contours:
            area = cv2.contourArea(contour)
            if area < self.min_area:
                continue

            x, y, w, h = cv2.boundingRect(contour)
            roi = depth_meters[y:y+h, x:x+w]
            valid_depths = roi[roi > 0]

            if len(valid_depths) < 100:
                continue
            if valid_depths.std() > 0.3:
                continue

            bbox_area = w * h
            fill_ratio = area / bbox_area if bbox_area > 0 else 0
            if fill_ratio < 0.3:
                continue

            cx = x + w // 2
            cy = y + h // 2
            avg_depth = np.median(valid_depths)

            detected.append({
                'bbox': (x, y, x+w, y+h),
                'centroid': (cx, cy),
                'depth': float(avg_depth),
                'area': float(area)
            })

        return detected

    def update(self, depth_meters):
        """Atualiza rastreamento com novo frame"""
        self.frame_counter += 1
        detections = self.detect_objects(depth_meters)

        if len(detections) == 0:
            for object_id in list(self.disappeared.keys()):
                self.disappeared[object_id] += 1
                if self.disappeared[object_id] > self.max_disappeared:
                    del self.objects[object_id]
                    del self.disappeared[object_id]
                    del self.centroids[object_id]
            return

        input_centroids = np.array([d['centroid'] for d in detections])

        if len(self.objects) == 0:
            for detection in detections:
                self._add_candidate(detection)
        else:
            object_ids = list(self.objects.keys())
            object_centroids = np.array([self.centroids[oid] for oid in object_ids])

            D = distance.cdist(object_centroids, input_centroids)
            rows = D.min(axis=1).argsort()
            cols = D.argmin(axis=1)[rows]

            used_rows = set()
            used_cols = set()

            for (row, col) in zip(rows, cols):
                if row in used_rows or col in used_cols:
                    continue
                if D[row, col] > 100:
                    continue

                object_id = object_ids[row]
                detection = detections[col]

                self.objects[object_id] = detection
                self.centroids[object_id] = detection['centroid']
                self.disappeared[object_id] = 0

                used_rows.add(row)
                used_cols.add(col)

            unused_rows = set(range(D.shape[0])) - used_rows
            for row in unused_rows:
                object_id = object_ids[row]
                self.disappeared[object_id] += 1

                if self.disappeared[object_id] > self.max_disappeared:
                    del self.objects[object_id]
                    del self.disappeared[object_id]
                    del self.centroids[object_id]

            unused_cols = set(range(D.shape[1])) - used_cols
            for col in unused_cols:
                self._add_candidate(detections[col])

    def _add_candidate(self, detection):
        """Só registra um objeto depois de aparecer em stable_frames frames"""
        centroid = detection['centroid']
        if centroid not in self.candidate_objects:
            self.candidate_objects[centroid] = {'count': 1, 'data': detection}
        else:
            self.candidate_objects[centroid]['count'] += 1
            if self.candidate_objects[centroid]['count'] >= self.stable_frames:
                self._register(detection)
                del self.candidate_objects[centroid]

    def _register(self, detection):
        """Registra novo objeto"""
        self.objects[self.next_object_id] = detection
        self.centroids[self.next_object_id] = detection['centroid']
        self.disappeared[self.next_object_id] = 0
        self.next_object_id += 1

    def get_tracked_objects(self):
        """Retorna objetos rastreados (mesmo formato do YOLO, usado pelo frontend)"""
        tracked = []
        for obj_id, obj in self.objects.items():
            x1, y1, x2, y2 = obj['bbox']
            cx, cy = self.centroids[obj_id]
            tracked.append({
                'id': str(obj_id),
                'bbox': {'x': int(x1), 'y': int(y1), 'w': int(x2 - x1), 'h': int(y2 - y1)},
                'centroid': {'x': int(cx), 'y': int(cy)},
                'depth': obj['depth'],
                'area': obj['area']
            })
        return tracked


class ObstacleDetector:
    """Detecta obstáculos usando dados dos sensores"""

    # Setores do LiDAR 2D em graus (0 = frente, positivo = esquerda)
    SCAN_SECTORS = {'left': (20, 70), 'center': (-20, 20), 'right': (-70, -20)}

    def __init__(self, safe_distance=0.5, height_threshold=1.5, corridor_half_width=0.3):
        self.safe_distance = safe_distance
        self.height_threshold = height_threshold
        # Meia largura do robô (raio ~0.2 m) + margem: só o que está nessa faixa bloqueia a frente
        self.corridor_half_width = corridor_half_width

    def analyze_scan(self, scan, max_range=10.0):
        """
        Analisa uma volta do LiDAR 2D: menor distância em cada setor frontal e
        'path_distance', a distância até o primeiro ponto no corredor à frente do robô
        """
        if scan is None:
            return None

        angles, ranges = scan
        degrees = np.degrees(angles)
        result = {'distances': {}, 'sensor': 'LIDAR2D'}
        for sector, (lo, hi) in self.SCAN_SECTORS.items():
            sel = ranges[(degrees >= lo) & (degrees <= hi) & (ranges > 0)]
            dist = float(sel.min()) if sel.size else max_range
            result[sector] = dist < self.safe_distance
            result['distances'][sector] = dist

        valid = ranges > 0
        ahead = ranges[valid] * np.cos(angles[valid])
        lateral = ranges[valid] * np.sin(angles[valid])
        in_path = ahead[(ahead > 0) & (np.abs(lateral) < self.corridor_half_width)]
        result['path_distance'] = float(in_path.min()) if in_path.size else max_range
        return result

    def analyze_height(self, depth_meters):
        """Analisa altura dos obstáculos usando a profundidade da câmera (metros)"""
        if depth_meters is None:
            return None

        height, width = depth_meters.shape

        roi_top = int(height * 0.3)
        roi_bottom = int(height * 0.7)
        roi = depth_meters[roi_top:roi_bottom, :]

        third = width // 3
        left_region = roi[:, :third]
        center_region = roi[:, third:2*third]
        right_region = roi[:, 2*third:]

        def check_height_region(region):
            valid = region[(region > 0.1) & (region < 3.0)]
            if len(valid) > 100:
                min_dist = np.min(valid)
                return {
                    'blocked': bool(min_dist < 0.8),
                    'distance': float(min_dist)
                }
            return {'blocked': False, 'distance': 3.0}

        left_status = check_height_region(left_region)
        center_status = check_height_region(center_region)
        right_status = check_height_region(right_region)

        return {
            'left': left_status['blocked'],
            'center': center_status['blocked'],
            'right': right_status['blocked'],
            'distances': {
                'left': left_status['distance'],
                'center': center_status['distance'],
                'right': right_status['distance']
            },
            'sensor': 'RealSense'
        }


def _json_default(obj):
    """Números/arrays do numpy (comuns com a profundidade da D435) viram tipos do Python no JSON"""
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    raise TypeError(f'Object of type {obj.__class__.__name__} is not JSON serializable')


def merge_obstacles(*sources):
    """Combina setores de vários sensores ficando com a menor distância de cada um"""
    sources = [s for s in sources if s]
    if not sources:
        return None
    merged = {'distances': {}, 'sensor': '+'.join(s.get('sensor', s.get('type', '?')) for s in sources)}
    for sector in ('left', 'center', 'right'):
        merged[sector] = any(s.get(sector) for s in sources)
        merged['distances'][sector] = min(s['distances'][sector] for s in sources)
    # Câmeras não têm corredor; para elas o setor central faz esse papel
    merged['path_distance'] = min(s.get('path_distance', s['distances']['center']) for s in sources)
    return merged


class AutonomousNavigator:
    """Navegação autônoma: anda, escaneia girando e desvia pelo lado mais livre"""

    def __init__(self):
        self.current_state = 'moving_forward'
        self.base_speed = AUTONOMOUS_SPEED  # padrão 60; o painel pode mudar
        self.rotation_counter = 0
        self.rotation_steps_45deg = 2
        self.rotation_direction = None  # 'left' ou 'right'

        # Controle de exploração: andar e girar para observar
        self.forward_counter = 0
        self.forward_steps = 15  # Quantos passos andar reto antes de escanear
        self.scan_counter = 0
        self.scan_steps = 6  # Quantos passos girar para escanear ao redor

        # Distância de segurança mínima (metros)
        self.safe_distance = 0.8

    def analyze_depth_distances(self, obstacles):
        """
        Analisa as distâncias esquerda/centro/direita
        Se esquerda está mais perto: gira sentido horário (direita) para se afastar
        Se direita está mais perto: gira sentido anti-horário (esquerda) para se afastar
        Retorna: 'left', 'right', ou None (sem obstáculos)
        """
        if not obstacles or 'distances' not in obstacles:
            return None

        distances = obstacles['distances']
        left_dist = distances.get('left', 3.0)
        center_dist = distances.get('center', 3.0)
        right_dist = distances.get('right', 3.0)

        # LiDAR 2D informa o corredor à frente; sem ele, qualquer setor perto bloqueia
        path_dist = obstacles.get('path_distance', min(left_dist, center_dist, right_dist))
        if path_dist > self.safe_distance:
            return None

        # Gira para o lado com mais espaço
        if left_dist < right_dist:
            return 'right'
        elif right_dist < left_dist:
            return 'left'

        # Se ambos igualmente pertos, default para direita
        return 'right'

    def decide_movement(self, obstacles):
        """
        Decide próximo movimento: alterna entre andar reto e girar para escanear
        Retorna (direção, velocidade, info)
        """
        detection_info = {
            'state': self.current_state,
            'forward_counter': self.forward_counter,
            'scan_counter': self.scan_counter
        }

        # Estado: girando para escanear ambiente
        if self.current_state == 'scanning':
            self.scan_counter += 1
            speed = int(self.base_speed * 0.5)  # Gira devagar

            if self.scan_counter < self.scan_steps:
                return 'rotate_right', speed, detection_info
            # Terminou o scan, volta a andar reto (passando pela checagem de obstáculos)
            self.scan_counter = 0
            self.forward_counter = 0
            self.current_state = 'moving_forward'

        # Estado: desviando de obstáculo
        if self.current_state == 'avoiding':
            self.rotation_counter += 1
            speed = int(self.base_speed * 0.6)

            command = 'rotate_left' if self.rotation_direction == 'left' else 'rotate_right'
            if self.rotation_counter < self.rotation_steps_45deg:
                return command, speed, detection_info
            # Ainda bloqueado: continua girando para o mesmo lado (evita oscilar esq/dir)
            if self.analyze_depth_distances(obstacles):
                self.rotation_counter = 0
                return command, speed, detection_info
            # Terminou o desvio, volta a andar reto (passando pela checagem de obstáculos)
            self.rotation_counter = 0
            self.rotation_direction = None
            self.current_state = 'moving_forward'

        # Estado: andando reto (com desvio de obstáculos)
        self.forward_counter += 1

        # Obstáculo tem prioridade sobre o escaneamento
        avoidance_direction = self.analyze_depth_distances(obstacles)
        if avoidance_direction:
            self.current_state = 'avoiding'
            self.rotation_counter = 0
            self.rotation_direction = avoidance_direction
            command = 'rotate_left' if avoidance_direction == 'left' else 'rotate_right'
            return command, int(self.base_speed * 0.6), detection_info

        if self.forward_counter >= self.forward_steps:
            self.current_state = 'scanning'
            self.scan_counter = 0
            return 'rotate_right', int(self.base_speed * 0.5), detection_info

        return 'forward', self.base_speed, detection_info


def same_direction(a, b):
    """True se dois vetores de motores apontam para o mesmo lado (mudar só a velocidade não conta como trocar)"""
    na = math.sqrt(sum(v * v for v in a))
    nb = math.sqrt(sum(v * v for v in b))
    if not na or not nb:
        return False
    return sum(x * y for x, y in zip(a, b)) / (na * nb) >= 0.7


class RobotController:
    """Controla o robô via Arduino (ou Arduino simulado na porta 'SIM')"""

    def __init__(self, sim_world=None):
        self.serial_port = None
        self.port_name = None
        self.speed = 150
        self.sim_world = sim_world
        self.reserved_ports = set()  # portas em uso por outros sensores (LiDAR)
        self.last_vec = (0, 0, 0)  # último comando enviado aos motores (o freio parte dele)
        self.last_sent = 0.0  # quando foi escrito na serial (repetições iguais não são reenviadas toda hora)
        # Força de cada motor e ajustes das teclas. O robô simulado é a cinemática pura: não usa o que foi acertado
        # no robô de verdade (senão a frente "acertada" para os motores reais desviaria no simulador)
        self.calibration = kinematics.Calibration() if sim_world is not None else kinematics.Calibration.load()

    def connect(self, port):
        """Conecta ao Arduino"""
        try:
            self.disconnect()

            if port in (SIM_PORT, f'/dev/{SIM_PORT}'):
                if self.sim_world is None:
                    raise IOError("porta SIM só existe com --sim")
                from simulator import SimArduino
                self.serial_port = SimArduino(self.sim_world)
            else:
                if port in self.reserved_ports:
                    raise IOError(f"{port} está sendo usada pelo LiDAR")
                self.serial_port = serial.Serial(port, 9600, timeout=1)
            self.port_name = port
            self.last_vec = (0, 0, 0)  # placa nova/reiniciada: parada
            self.last_sent = 0.0
            print(f"✓ Conectado ao Arduino na porta {port}")
            return True
        except Exception as e:
            print(f"✗ Erro ao conectar: {e}")
            self.serial_port = None
            return False

    def disconnect(self):
        if self.serial_port:
            try:
                self.send_command(0, 0, 0)
                self.serial_port.close()
            except Exception:
                pass
            print(f"✗ Arduino desconectado ({self.port_name})")
        self.serial_port = None
        self.port_name = None

    def is_connected(self):
        """Verifica se está conectado"""
        return self.serial_port is not None and self.serial_port.is_open

    def send_command(self, m1, m2, m3):
        """Envia comando direto para os motores"""
        if not self.is_connected():
            return False

        try:
            # Teto de PWM no sistema (o Arduino só limita em 255): nada passa de kinematics.HARD_MAX_PWM
            m1, m2, m3 = (kinematics.clamp_pwm(v) for v in (m1, m2, m3))
            now = time.monotonic()
            if (m1, m2, m3) == self.last_vec and any(self.last_vec) and now - self.last_sent < REPEAT_REFRESH_S:
                return True  # mesmo movimento de novo (o botão repete a cada 0,15 s): não enche a serial de ruído
            command = f"{m1},{m2},{m3}\n"
            print(f"📤 ENVIANDO PARA ARDUINO: {command.strip()}")
            self.serial_port.write(command.encode())
            self.last_vec = (m1, m2, m3)
            self.last_sent = now
            return True
        except Exception as e:
            print(f"✗ Erro ao enviar comando: {e}")
            return False

    def vector(self, direction, level):
        """PWM (M1, M2, M3) de uma direção na velocidade `level` (padrão 60), ou None se a direção não existe.

        Vem da cinemática do robô de 3 rodas com a calibração dos motores (kinematics.py): "lado" é lado de
        verdade (não diagonal) e frente/trás saem retos, dentro dos limites de PWM do nível.
        """
        return kinematics.direction_vector(direction, level, self.calibration)

    def move(self, direction, speed):
        """Move o robô em uma direção; `speed` é o nível de velocidade (padrão 60)"""
        vec = self.vector(direction, speed)
        return self.send_command(*vec) if vec else False

    def get_available_ports(self):
        """Lista portas seriais disponíveis (sem as do LiDAR)"""
        ports = []
        try:
            ports = [p.device for p in serial.tools.list_ports.comports()
                     if p.device not in self.reserved_ports and 'ttyS' not in p.device]
        except Exception as e:
            print(f"✗ Erro ao listar portas: {e}")
        if self.sim_world is not None:
            ports.insert(0, SIM_PORT)
        return ports


class SensorManager:
    """Câmera frontal (C270), RealSense D435 e LiDAR 2D"""

    def __init__(self, camera=None, realsense=None, lidar=None):
        self.camera = camera
        self.realsense = realsense
        self.lidar = lidar

    def start(self):
        for attr in ('camera', 'realsense', 'lidar'):
            sensor = getattr(self, attr)
            if sensor is None:
                continue
            try:
                ok = sensor.start()
            except Exception as e:
                print(f"✗ Falha ao iniciar {sensor.name}: {e}")
                ok = False
            if not ok:
                setattr(self, attr, None)

        print(f"\n{'='*50}")
        print("SENSORES:")
        print(f"  Câmera: {self.camera.name if self.camera else '✗ OFFLINE'}")
        print(f"  RealSense: {self.realsense.name if self.realsense else '✗ OFFLINE'}")
        print(f"  LiDAR:  {self.lidar.name + ' em ' + str(self.lidar.port) if self.lidar else '✗ OFFLINE'}")
        print(f"{'='*50}\n")

    def capture(self):
        """Lê um frame de cada câmera: {nome: {'camera', 'color', 'depth'}}"""
        frames = {}
        for key, cam in (('camera', self.camera), ('realsense', self.realsense)):
            if cam is None:
                continue
            color, depth = cam.read()
            if color is not None:
                frames[key] = {'camera': cam, 'color': color, 'depth': depth}
        return frames

    def get_scan(self):
        return self.lidar.get_scan() if self.lidar else None

    def status(self):
        def st(sensor):
            return sensor.status() if sensor else {'online': False}
        return {'camera': st(self.camera), 'realsense': st(self.realsense), 'lidar': st(self.lidar)}

    def stop(self):
        for sensor in (self.camera, self.realsense, self.lidar):
            if sensor:
                try:
                    sensor.stop()
                except Exception:
                    pass


def encode_jpeg(image, quality=80):
    _, buffer = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return base64.b64encode(buffer).decode('utf-8')


def scan_to_message(scan, max_points=360):
    """Reduz a volta do LiDAR para enviar ao frontend (ângulos em graus)"""
    if scan is None:
        return None
    angles, ranges = scan
    step = max(1, len(angles) // max_points)
    return {
        'angles': np.round(np.degrees(angles[::step]), 1).tolist(),
        'ranges': np.round(ranges[::step], 3).tolist(),
    }


class WebSocketServer:
    """Servidor WebSocket para comunicação com interface web"""

    def __init__(self, robot_controller, sensor_manager, obstacle_detector, navigator, follow=None):
        self.robot = robot_controller
        self.sensors = sensor_manager
        self.detector = obstacle_detector
        self.navigator = navigator
        # "Me siga": a pessoa é reconhecida pelo processo do verpessoa (person_follow.py explica o fluxo)
        self.follow = follow or person_follow.FollowSession()
        self._pulse_end_scheduled = None

        # YOLO é carregado só quando ligado na interface
        self.yolo_tracker = None
        self.use_yolo = False
        self.basic_tracker = ObjectTracker()
        # Uma thread só para sensores/visão: não trava o loop do WebSocket
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='perception')

        self.clients = set()
        self.lite_clients = set()  # ex.: celular de controle: recebe o estado, sem imagens nem LiDAR
        self.lite_camera = set()  # dos lite, quem também quer a imagem da câmera principal (preview do celular)
        self.autonomous_mode = False
        self.running = True
        self.tablet_connected = False
        self.robot_moving = False
        self.last_move_time = 0  # Para detectar timeout de movimento manual
        self.last_navigation = None
        self.voice_task = None  # movimento curto disparado por comando de voz
        self.voice_last_move = -1e9  # quando o último comando de voz de movimento foi aceito
        # Calibração do robô de verdade: grava em calibracao_robo.json. No simulador (--sim) não grava e começa na
        # cinemática pura, para brincar na tela não sobrescrever os valores acertados no robô.
        self.persist_calibration = True
        self.default_calibration = kinematics.Calibration.tuned
        self.brake_task = None  # freio suave do controle manual (soltar o botão, trocar de direção)
        self.pending_vec = None  # movimento pedido durante a freada: começa quando ela acabar
        self.hold_deadline = None  # movimento "segurando" (celular): para se o comando não for renovado

    async def register(self, websocket):
        """Registra novo cliente e envia o estado atual para ele"""
        self.clients.add(websocket)
        print(f"✓ Cliente conectado. Total: {len(self.clients)}")
        for message in (
            {'type': 'ports_list', 'ports': self.robot.get_available_ports()},
            {'type': 'serial_status', 'connected': self.robot.is_connected(), 'port': self.robot.port_name,
             'initial': True},
            {'type': 'autonomous_status', 'enabled': self.autonomous_mode},
            {'type': 'yolo_status', 'enabled': self.use_yolo, 'initial': True},
            self.calibration_message(),
            self.follow.status_message(initial=True),
        ):
            await websocket.send(json.dumps(message))

    async def unregister(self, websocket):
        """Remove cliente"""
        self.clients.discard(websocket)
        self.lite_clients.discard(websocket)
        self.lite_camera.discard(websocket)
        self.follow.viewers.discard(websocket)
        print(f"✗ Cliente desconectado. Total: {len(self.clients)}")
        if websocket is self.follow.ws:
            was_following = self.follow.enabled
            self.follow.detach()
            print("✗ verpessoa (seguir pessoa) desconectado")
            if was_following:
                await self.stop_following('follower_offline', clear=False)
            else:
                await self.send_to_all(self.follow.status_message('follower_offline'))
        if not any(client is not self.follow.ws for client in self.clients):
            # Ninguém mais controlando (o verpessoa não conta): por segurança para o robô
            self.cancel_brake()
            self.autonomous_mode = False
            if self.follow.enabled:
                await self.stop_following('no_clients')
            self.robot.move('stop', 0)
            self.robot_moving = False

    async def send_to_all(self, message):
        """Envia mensagem para todos os clientes (menos o verpessoa, que só recebe o que é dele)"""
        clients = [client for client in list(self.clients) if client is not self.follow.ws]
        if not clients:
            return
        sensor_data = message.get('type') == 'sensor_data'
        payloads = {}

        def payload_for(client):
            # Modo leve (celular, tela "Ver pessoa"): sem imagens nem LiDAR; camera=true mantém a câmera principal,
            # e quem está vendo a pessoa mantém a imagem analisada pelo verpessoa
            if sensor_data and client in self.lite_clients:
                key = ('lite', client in self.lite_camera, client in self.follow.viewers)
            else:
                key = 'full'
            if key not in payloads:
                data = message
                if key != 'full':
                    _, camera, viewer = key
                    data = {k: v for k, v in message.items() if k not in LITE_DROPPED_KEYS
                            or (camera and k == 'camera_image') or (viewer and k == 'follow_image')}
                payloads[key] = json.dumps(data, default=_json_default)
            return payloads[key]

        await asyncio.gather(*[client.send(payload_for(client)) for client in clients], return_exceptions=True)

    async def handle_client(self, websocket):
        """Gerencia comunicação com cliente"""
        await self.register(websocket)
        try:
            async for message in websocket:
                try:
                    data = json.loads(message)
                except json.JSONDecodeError:
                    print(f"⚠ Mensagem inválida ignorada: {message[:80]!r}")
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get('type') == 'set_lite':
                    enabled = data.get('enabled', True)
                    (self.lite_clients.add if enabled else self.lite_clients.discard)(websocket)
                    # camera=true: continua recebendo só a imagem da câmera principal (preview do celular)
                    (self.lite_camera.add if enabled and data.get('camera') else self.lite_camera.discard)(websocket)
                    continue
                if data.get('type') in FOLLOW_MESSAGES:
                    await self.handle_follow_message(websocket, data)
                    continue
                await self.process_command(data)
        except websockets.ConnectionClosed:
            pass
        finally:
            await self.unregister(websocket)

    def _convert_tracking_to_obstacles(self, tracked_objects, frame_width=640):
        """Converte objetos rastreados do YOLO em formato de obstáculos"""
        obstacles = {
            'type': 'yolo',
            'sensor': 'YOLO',
            'left': False,
            'center': False,
            'right': False,
            'distances': {'left': 10.0, 'center': 10.0, 'right': 10.0}
        }

        # Divide frame em 3 setores
        left_sector = frame_width // 3
        right_sector = 2 * frame_width // 3

        for obj in tracked_objects or []:
            bbox = obj.get('bbox', {})
            center_x = bbox.get('x', 0) + bbox.get('w', 0) // 2
            depth = obj.get('depth') or 10.0

            if center_x < left_sector:
                sector = 'left'
            elif center_x < right_sector:
                sector = 'center'
            else:
                sector = 'right'

            if depth < obstacles['distances'][sector]:
                obstacles['distances'][sector] = depth
                # Marca como obstáculo se estiver perto (< 1.5m)
                if depth < 1.5:
                    obstacles[sector] = True

        return obstacles

    async def process_command(self, data):
        """Processa comandos recebidos"""
        cmd_type = data.get('type')

        if cmd_type == 'discover_ports':
            ports = self.robot.get_available_ports()
            await self.send_to_all({'type': 'ports_list', 'ports': ports})

        elif cmd_type == 'connect_serial':
            port = data.get('port')
            success = self.robot.connect(port)
            await self.send_to_all({
                'type': 'serial_status',
                'connected': success,
                'port': port if success else None
            })

        elif cmd_type == 'disconnect_serial':
            self.cancel_brake()
            self.autonomous_mode = False
            if self.follow.enabled:
                await self.stop_following('stopped')
            self.robot.disconnect()
            self.robot_moving = False
            await self.send_to_all({'type': 'serial_status', 'connected': False, 'port': None})
            await self.send_to_all({'type': 'autonomous_status', 'enabled': False})

        elif cmd_type == 'voice_command':
            await self.handle_voice_command(data.get('command'), data.get('text', ''), data.get('source', 'browser'))

        elif cmd_type == 'follow':
            # Tela "Ver pessoa" / painel: {action: 'start', move: true|false} trava na pessoa do centro; 'stop' larga
            if data.get('action') == 'start':
                await self.start_following(move=data.get('move', True) is not False, source='panel')
            elif data.get('action') == 'stop':
                await self.stop_following('stopped')

        elif cmd_type == 'move':
            self.cancel_voice_move()
            now = asyncio.get_running_loop().time()
            if 'm1' in data and 'm2' in data and 'm3' in data:
                vec = (int(data['m1']), int(data['m2']), int(data['m3']))
                if self.follow.enabled:
                    if not any(vec) and data.get('soft'):
                        return  # soltou um botão: o "me siga" continua (sem freio por cima dele)
                    await self.stop_following('manual')  # o controle manual (ou o PARAR) assume
                self.manual_move(vec, soft=bool(data.get('soft')), hold=bool(data.get('hold')), now=now)
            else:
                direction = data.get('direction')
                if self.follow.enabled:
                    await self.stop_following('manual')
                self.cancel_brake()
                self.robot.move(direction, data.get('speed', 150))
                is_moving = direction != 'stop'
                self.robot_moving = is_moving
                if is_moving:
                    self.last_move_time = now
                self.hold_deadline = None

        elif cmd_type == 'drive':
            # Teclado numérico: 7 8 9 / 4 5 6 / 1 2 3 = as 8 direções, 5 = parar; 'cw'/'ccw' giram no lugar.
            # `speed` é o nível de velocidade (60 a 100, padrão 60).
            self.cancel_voice_move()
            now = asyncio.get_running_loop().time()
            try:
                level = float(data.get('speed', kinematics.BASE_LEVEL))
                vec = kinematics.numpad_vector(data.get('key'), level, self.robot.calibration)
            except (KeyError, ValueError, TypeError):
                print(f"⚠ drive ignorado (tecla inválida): {data.get('key')!r}")
                return
            # Soltar o botão do celular (5 com soft) não larga a pessoa; andar ou apertar PARAR/5, sim
            if self.follow.enabled:
                if not any(vec) and data.get('soft'):
                    return
                await self.stop_following('manual')
            self.manual_move(vec, soft=bool(data.get('soft')), hold=bool(data.get('hold')), now=now)

        elif cmd_type == 'get_calibration':
            await self.send_to_all(self.calibration_message())

        elif cmd_type == 'set_calibration':
            cal = self.robot.calibration
            try:
                new = kinematics.Calibration(
                    ganhos=data.get('ganhos', cal.ganhos),
                    correcao_lateral=data.get('correcao_lateral', cal.correcao_lateral),
                    correcao_giro=data.get('correcao_giro', cal.correcao_giro),
                    teclas=data.get('teclas', cal.teclas),
                ).validate()
            except (ValueError, TypeError) as e:
                await self.send_to_all({'type': 'calibration_error', 'error': str(e)})
                await self.send_to_all(self.calibration_message())  # a tela volta ao valor válido
                return
            self.robot.calibration = new
            self.save_calibration()
            await self.send_to_all(self.calibration_message())

        elif cmd_type == 'set_key_pwm':
            # Ajuste à mão do PWM de UMA tecla (nível 60): {key: '4', pwm: [m1, m2, m3]}; pwm = null volta à conta
            cal = self.robot.calibration
            teclas = dict(cal.teclas)
            key = str(data.get('key'))
            opposite = kinematics.OPPOSITE_KEY.get(key) if data.get('espelhar') else None
            if data.get('pwm') is None:
                teclas.pop(key, None)
                if opposite:
                    teclas.pop(opposite, None)
            else:
                teclas[key] = data['pwm']
                if opposite:  # a tecla oposta recebe o inverso (cada motor com o sinal trocado)
                    try:
                        teclas[opposite] = [-int(round(v)) for v in data['pwm']]
                    except (TypeError, ValueError):
                        pass  # o valor ruim é recusado na validação abaixo
            try:
                if key not in kinematics.TUNABLE_KEYS:
                    raise ValueError(f'tecla inválida: {key!r}')
                new = kinematics.Calibration(ganhos=cal.ganhos, correcao_lateral=cal.correcao_lateral,
                                             correcao_giro=cal.correcao_giro, teclas=teclas).validate()
            except (ValueError, TypeError) as e:
                await self.send_to_all({'type': 'calibration_error', 'error': str(e)})
                await self.send_to_all(self.calibration_message())
                return
            self.robot.calibration = new
            self.save_calibration()
            await self.send_to_all(self.calibration_message())

        elif cmd_type == 'reset_calibration':
            self.robot.calibration = self.default_calibration()
            self.save_calibration()
            await self.send_to_all(self.calibration_message())

        elif cmd_type == 'set_autonomous':
            self.hold_deadline = None
            self.cancel_brake()
            self.cancel_voice_move()
            if self.follow.enabled:
                await self.stop_following('stopped')  # ligar o autônomo ou a parada de emergência largam a pessoa
            self.autonomous_mode = data.get('enabled', False)
            if 'speed' in data:
                self.navigator.base_speed = data['speed']
            if not self.autonomous_mode:
                self.robot.move('stop', 0)
                self.robot_moving = False
            await self.send_to_all({'type': 'autonomous_status', 'enabled': self.autonomous_mode})

        elif cmd_type == 'set_autonomous_speed':
            self.navigator.base_speed = data.get('speed', AUTONOMOUS_SPEED)

        elif cmd_type == 'toggle_yolo':
            await self.set_yolo(data.get('enabled', False))

        elif cmd_type == 'robot_face_heartbeat':
            self.tablet_connected = True

    def save_calibration(self):
        if self.persist_calibration:
            self.robot.calibration.save()

    def calibration_message(self):
        cal = self.robot.calibration
        return {'type': 'calibration', **cal.to_dict(),
                'tabela': kinematics.key_table(kinematics.BASE_LEVEL, cal),  # o que cada tecla envia no nível 60
                'limites': {
            'pwm_min_base': kinematics.PWM_MIN_BASE, 'pwm_max_base': kinematics.PWM_MAX_BASE,
            'nivel_base': kinematics.BASE_LEVEL, 'nivel_min': kinematics.LEVEL_MIN, 'nivel_max': kinematics.LEVEL_MAX,
            'razao_max_ganhos': kinematics.MAX_GAIN_RATIO, 'pwm_teto': kinematics.HARD_MAX_PWM,
        }}

    def cancel_brake(self):
        if self.brake_task and not self.brake_task.done():
            self.brake_task.cancel()
        self.brake_task = None
        self.pending_vec = None

    def manual_move(self, vec, soft, hold, now):
        """Movimento manual (painel ou celular), com freio suave:

        - soltar o botão (soft) ou trocar de direção: freia em BRAKE_S s (cai à metade) e então para/troca;
        - parada normal (m = 0,0,0 sem soft: botão PARAR) corta na hora, até no meio de uma freada.
        """
        moving = any(self.robot.last_vec)
        braking = self.brake_task is not None and not self.brake_task.done()
        print(f"🎮 COMANDO RECEBIDO DO FRONTEND: M1={vec[0]}, M2={vec[1]}, M3={vec[2]}" + (" (soft)" if soft else ""))

        if not any(vec):
            self.hold_deadline = None
            if soft and (moving or braking):
                if not braking:  # soltou o botão: não corta de uma vez
                    self.brake_task = asyncio.create_task(self._brake_manual())
                return
            self.cancel_brake()
            self.robot.send_command(0, 0, 0)
            self.robot_moving = False
            return

        self.hold_deadline = now + HOLD_TIMEOUT_S if hold else None  # hold: o cliente tem que renovar
        if braking:
            self.pending_vec = vec  # começa quando a freada acabar
            return
        if moving and not same_direction(self.robot.last_vec, vec):
            self.pending_vec = vec  # trocou de direção: freia (rápido, proporcional à velocidade) antes de virar
            self.brake_task = asyncio.create_task(self._brake_manual(direction_change=True))
            return
        self.robot.send_command(*vec)
        self.robot_moving = True
        self.last_move_time = now

    @staticmethod
    def direction_brake_s(vec):
        """Tempo da freada na troca de direção: proporcional à velocidade (o motor mais exigido)."""
        return DIRECTION_BRAKE_S * max(abs(v) for v in vec) / DIRECTION_BRAKE_REF_PWM

    async def _brake(self, duration=None):
        """ABS: em `duration` s (BRAKE_S por padrão) reduz o movimento atual à metade e então para.

        Nunca desce abaixo do que o motor consegue girar (kinematics.MIN_RUN_PWM): se a metade ficaria abaixo
        disso, a descida vai só até esse mínimo.
        """
        vec0 = self.robot.last_vec
        active = [abs(v) for v in vec0 if v]
        if not active:
            return
        duration = BRAKE_S if duration is None else duration
        k_end = max(BRAKE_FACTOR, kinematics.MIN_RUN_PWM / min(active))
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        self.robot_moving = True
        step = max(0.02, min(BRAKE_STEP_S, duration / 4))
        while k_end < 1.0 and (elapsed := loop.time() - t0) < duration:
            k = 1.0 - (1.0 - k_end) * elapsed / duration
            self.robot.send_command(*(round(v * k) for v in vec0))
            self.last_move_time = loop.time()  # o timeout do movimento manual não pode achar que parou
            await asyncio.sleep(step)
        self.robot.move('stop', 0)
        self.robot_moving = False

    async def _brake_manual(self, direction_change=False):
        await self._brake(self.direction_brake_s(self.robot.last_vec) if direction_change else None)
        vec, self.pending_vec = self.pending_vec, None
        loop = asyncio.get_running_loop()
        if vec and any(vec) and (self.hold_deadline is None or loop.time() < self.hold_deadline):
            self.robot.send_command(*vec)  # o movimento pedido durante a freada
            self.robot_moving = True
            self.last_move_time = loop.time()

    def cancel_voice_move(self):
        if self.voice_task and not self.voice_task.done():
            self.voice_task.cancel()
        self.voice_task = None

    async def handle_voice_command(self, command, text, source):
        """Executa um comando de voz e avisa todas as interfaces"""
        print(f"🎙️ COMANDO DE VOZ ({source}): {command} | \"{text}\"")
        now = asyncio.get_running_loop().time()
        if (command in VOICE_MOVES or command == 'me_segue') and now - self.voice_last_move < VOICE_DEDUP_S:
            print(f"   ↳ ignorado: outro reconhecedor já mandou esse comando há {now - self.voice_last_move:.1f}s")
            await self.send_to_all({'type': 'voice_command', 'command': command, 'text': text,
                                    'source': source, 'status': 'duplicate', 'running': False})
            return
        self.cancel_voice_move()
        self.cancel_brake()
        status = 'ok'

        if command == 'parar':
            self.voice_last_move = -1e9  # depois de parar, um novo comando é aceito na hora
            self.autonomous_mode = False
            if self.follow.enabled:
                await self.stop_following('voice_stop')
            self.robot.move('stop', 0)
            self.robot_moving = False
            await self.send_to_all({'type': 'autonomous_status', 'enabled': False})
        elif command in ('autonomo', 'manual'):
            await self.process_command({'type': 'set_autonomous', 'enabled': command == 'autonomo'})
        elif command == 'me_segue':
            # "José, me siga": trava na pessoa mais perto do centro da câmera e anda atrás dela
            self.voice_last_move = now
            status = await self.start_following(move=True, source=source)
            if status == 'ok' and not self.robot.is_connected():
                status = 'no_robot'  # travou e mostra na tela, mas sem Arduino não anda
        elif command in VOICE_MOVES:
            if not self.robot.is_connected():
                status = 'no_robot'
            else:
                self.autonomous_mode = False
                if self.follow.enabled:
                    await self.stop_following('manual')
                await self.send_to_all({'type': 'autonomous_status', 'enabled': False})
                direction, seconds = VOICE_MOVES[command]
                self.voice_last_move = now
                self.voice_task = asyncio.create_task(self._voice_move(command, direction, seconds))
        elif command in VOICE_PENDING:
            status = 'not_implemented'
        else:
            status = 'unknown'

        # running=True: um voice_command_done chega quando o movimento terminar (o José espera por ele)
        await self.send_to_all({'type': 'voice_command', 'command': command, 'text': text,
                                'source': source, 'status': status, 'running': self.voice_task is not None})

    async def _voice_move(self, command, direction, seconds):
        loop = asyncio.get_running_loop()
        try:
            # Se for cancelado, quem cancelou (outro comando, joystick, autônomo) assume os motores
            vec = self.robot.vector(direction, VOICE_SPEED)
            if any(self.robot.last_vec) and not same_direction(self.robot.last_vec, vec):
                await self._brake(self.direction_brake_s(self.robot.last_vec))  # andava para outro lado: freia antes
            end = loop.time() + seconds
            self.robot.send_command(*vec)
            self.robot_moving = True
            # Velocidade cheia até faltar BRAKE_S; os últimos BRAKE_S segundos são a freada suave
            while loop.time() < end - BRAKE_S:
                # Mantém last_move_time em dia para o timeout de movimento manual não marcar como parado
                self.last_move_time = loop.time()
                await asyncio.sleep(0.1)
            await self._brake()
        finally:
            await self.send_to_all({'type': 'voice_command_done', 'command': command})

    # ---- Seguir pessoa ("José, me siga"), com o verpessoa ----

    async def send_follower(self, message):
        """Mensagem direta para o processo do verpessoa"""
        ws = self.follow.ws
        if ws is None:
            return False
        try:
            await ws.send(json.dumps(message, default=_json_default))
            return True
        except Exception as e:
            print(f"⚠ Falha ao falar com o verpessoa: {e}")
            return False

    async def handle_follow_message(self, websocket, data):
        kind = data.get('type')
        if kind == 'follow_view':
            # Uma tela quer ver a pessoa: a percepção roda mesmo sem estar seguindo ninguém
            (self.follow.viewers.add if data.get('enabled', True) else self.follow.viewers.discard)(websocket)
            return
        if kind == 'follow_hello':
            if data.get('protocol') != person_follow.FOLLOW_PROTOCOL:
                print(f"⚠ verpessoa com protocolo {data.get('protocol')!r} (esperado {person_follow.FOLLOW_PROTOCOL})")
            previous = self.follow.ws
            if previous is not None and previous is not websocket:
                print("⚠ Outro verpessoa conectou: o anterior deixa de ser usado")
                if self.follow.enabled:
                    await self.stop_following('follower_offline', clear=False)
            self.follow.attach(websocket, data)
            print(f"✓ verpessoa conectado: {self.follow.info.get('device', '?')} {self.follow.info.get('models', '')}")
            await self.send_to_all(self.follow.status_message('follower_online'))
            return
        if websocket is not self.follow.ws:
            return  # só o verpessoa registrado manda as próximas
        if kind == 'follow_ready':
            self.follow.ready = True
        elif kind == 'follow_observation':
            for request, result in self.follow.handle_observation(data):
                await self.follow_command_done(request, result)
            obs = self.follow.observation
            if self.follow.enabled and obs is not None and obs.state == 'LOST':
                await self.stop_following('lost')  # passou do target.lost_timeout_s sem ver a pessoa

    async def follow_command_done(self, request, result):
        if request.get('action') != 'lock' or request.get('id') != self.follow.active_lock:
            return
        if result.get('applied'):
            self.follow.locked_generation = result.get('target_generation')
            print(f"🔒 Travado na pessoa #{self.follow.locked_generation}")
            await self.send_to_all(self.follow.status_message('locked', target_generation=self.follow.locked_generation))
        else:
            reason = result.get('reason', '?')
            print(f"✗ Não travou em ninguém ({reason})")
            await self.stop_following('no_person', clear=False, reason=reason)

    async def start_following(self, move=True, source='panel'):
        """Trava na pessoa mais perto do centro da imagem (troca de pessoa se já seguia outra) e passa a segui-la"""
        if not self.follow.connected:
            print("✗ Seguir pessoa: o verpessoa não está rodando (./start.sh --seguir)")
            await self.send_to_all(self.follow.status_message('follower_offline'))
            return 'no_follower'
        self.cancel_voice_move()
        self.cancel_brake()
        self.hold_deadline = None
        if self.autonomous_mode:
            self.autonomous_mode = False
            await self.send_to_all({'type': 'autonomous_status', 'enabled': False})
        self.robot.move('stop', 0)
        self.robot_moving = False
        command = self.follow.new_command('lock', move=move, source=source)
        self.follow.active_lock = command['id']
        self.follow.enabled = True
        self.follow.move = move
        self.follow.controller.reset()
        self.follow.action = {'direction': 'stop', 'level': 0, 'reason': 'travando na pessoa'}
        await self.send_follower(command)
        print(f"👣 Seguir pessoa ({source}{'' if move else ', só travar'}): travando na pessoa do centro")
        await self.send_to_all(self.follow.status_message('locking'))
        return 'ok'

    async def stop_following(self, event='stopped', clear=True, **extra):
        """Larga a pessoa. Quem chamou por causa de outro comando (manual, autônomo) assume os motores depois."""
        was_moving = self.follow.enabled and self.follow.move and any(self.robot.last_vec)
        self.follow.enabled = False
        self.follow.active_lock = None
        self.follow.controller.reset()
        self.follow.action = {'direction': 'stop', 'level': 0, 'reason': ''}
        if was_moving:
            self.robot.move('stop', 0)
            self.robot_moving = False
        if clear and self.follow.connected:
            await self.send_follower(self.follow.new_command('clear'))
        print(f"👣 Parou de seguir ({event})")
        await self.send_to_all(self.follow.status_message(event, **extra))

    def follow_step(self, message, scan=None):
        """Uma decisão do controlador (10 Hz) com os obstáculos e o LiDAR desta volta do loop"""
        now = time.monotonic()
        obstacles = merge_obstacles(message.get('ground_obstacles'), message.get('height_obstacles'))
        path = obstacles.get('path_distance') if obstacles else None
        controller = self.follow.controller
        direction, level, reason = controller.decide(now, self.follow.observation, path, self.follow.people(scan))
        action = {'direction': direction, 'level': level, 'reason': reason}
        would = person_follow.DIRECTION_LABEL.get(direction, direction)
        if not self.follow.move:
            action.update(direction='stop', level=0, reason=f'só travando ({reason}; andaria: {would})')
        elif not self.robot.is_connected():
            action['reason'] = f'Arduino desconectado (andaria: {would})'
        else:
            if direction == 'stop':
                if any(self.robot.last_vec):
                    self.robot.move('stop', 0)
            else:
                self.robot.move(direction, level)
                self.last_move_time = asyncio.get_running_loop().time()
            self.robot_moving = direction != 'stop'
            # Pulso de giro: para exatamente no fim (o loop só volta daqui a 100 ms)
            if controller.turn_direction and controller.turn_until != self._pulse_end_scheduled:
                self._pulse_end_scheduled = controller.turn_until
                asyncio.get_running_loop().call_later(
                    max(0.0, controller.turn_until - now), self._end_turn_pulse, controller.turn_until)
        self.follow.action = action

    def _end_turn_pulse(self, turn_until):
        controller = self.follow.controller
        if self.follow.enabled and self.follow.move and controller.turn_until == turn_until \
                and controller.turn_direction and any(self.robot.last_vec):
            self.robot.move('stop', 0)
            self.robot_moving = False

    async def set_yolo(self, enabled):
        if enabled and self.sensors.camera is None and self.sensors.realsense is None:
            await self.send_to_all({'type': 'yolo_status', 'enabled': False,
                                    'error': 'Nenhuma câmera disponível'})
            return

        if enabled and self.yolo_tracker is None:
            try:
                from robot_tracking_system import MultiCameraTracker
                print("⏳ Carregando modelo YOLO...")
                loop = asyncio.get_running_loop()
                self.yolo_tracker = await loop.run_in_executor(self.executor, MultiCameraTracker)
                print("✓ YOLO carregado")
            except Exception as e:
                print(f"✗ Falha ao carregar YOLO: {e}")
                await self.send_to_all({'type': 'yolo_status', 'enabled': False,
                                        'error': f'Falha ao carregar YOLO: {e}'})
                return

        self.use_yolo = enabled
        if not enabled and self.yolo_tracker:
            self.yolo_tracker.cleanup()
        await self.send_to_all({'type': 'yolo_status', 'enabled': self.use_yolo})

    def perceive(self):
        """Lê todos os sensores e monta a parte de visão/obstáculos da mensagem (roda em thread)"""
        message = {}
        frames = self.sensors.capture()
        scan = self.sensors.get_scan()

        # Seguir pessoa: a imagem crua (antes das caixas do YOLO) vai para o verpessoa, só quando ele está livre
        if self.follow.wants_frames():
            try:
                follow_frame = self.follow.build_frame(frames, scan)
            except Exception as e:
                print(f"⚠ Não consegui montar o quadro para o verpessoa: {e}")
                follow_frame = None
            if follow_frame is not None:
                message['_follow_frame'] = follow_frame
        if self.follow.enabled:
            message['_scan'] = scan  # o LiDAR desta volta, para a zona de 1 m em volta das pessoas

        ground_obstacles = self.detector.analyze_scan(scan)
        if ground_obstacles:
            message['ground_obstacles'] = ground_obstacles
        lidar_msg = scan_to_message(scan)
        if lidar_msg:
            message['lidar_scan'] = lidar_msg

        height_obstacles = None
        if self.use_yolo and self.yolo_tracker:
            try:
                self.yolo_tracker.process_frame(frames, scan)
                tracked = self.yolo_tracker.get_tracked_objects()
                message['tracked_objects'] = tracked
                message['tracking_mode'] = 'yolo'
                main = frames.get('camera') or frames.get('realsense')
                width = main['color'].shape[1] if main else 640
                height_obstacles = self._convert_tracking_to_obstacles(
                    [o for o in tracked if o['camera'] == ('camera' if 'camera' in frames else 'realsense')], width)
            except Exception as e:
                print(f"❌ Erro no YOLO tracking: {e}")
                import traceback
                traceback.print_exc()
                message['tracking_mode'] = 'error'
        else:
            message['tracking_mode'] = 'basic'
            for data in frames.values():
                data['annotated'] = data['color']
            realsense = frames.get('realsense')
            if realsense is not None and realsense['depth'] is not None:
                self.basic_tracker.update(realsense['depth'])
                tracked = self.basic_tracker.get_tracked_objects()
                # O painel desenha as caixas na câmera indicada aqui
                for obj in tracked:
                    obj['camera'] = 'realsense'
                message['tracked_objects'] = tracked

        realsense = frames.get('realsense')
        if realsense is not None and realsense['depth'] is not None and height_obstacles is None:
            height_obstacles = self.detector.analyze_height(realsense['depth'])
        if height_obstacles:
            message['height_obstacles'] = height_obstacles

        # Câmera principal = C270; se só houver a RealSense, ela vira a principal
        if 'camera' in frames:
            message['camera_image'] = encode_jpeg(frames['camera']['annotated'])
            if realsense is not None:
                message['realsense_image'] = encode_jpeg(realsense['annotated'])
        elif realsense is not None:
            message['camera_image'] = encode_jpeg(realsense['annotated'])
            message['realsense_image'] = message['camera_image']

        message['sensors_status'] = self.sensors.status()
        return message

    async def sensor_loop(self):
        """Loop principal de leitura dos sensores"""
        print("\n🔄 Iniciando loop de sensores...")
        loop = asyncio.get_running_loop()
        last_tablet_check = loop.time()

        while self.running:
            try:
                loop_start = loop.time()

                if loop_start - last_tablet_check > 5:
                    self.tablet_connected = False
                    last_tablet_check = loop_start

                # Trava de segurança do controle por toque: comando não renovado = para os motores
                if self.hold_deadline is not None and loop_start > self.hold_deadline:
                    self.hold_deadline = None
                    self.cancel_brake()
                    self.robot.move('stop', 0)
                    self.robot_moving = False

                # Detecta timeout de movimento manual (0.3s sem comando = parado)
                if not self.autonomous_mode and self.robot_moving:
                    if loop_start - self.last_move_time > 0.3:
                        self.robot_moving = False

                message = {
                    'type': 'sensor_data',
                    'timestamp': loop_start,
                    'tablet_connected': self.tablet_connected,
                }
                message.update(await loop.run_in_executor(self.executor, self.perceive))

                follow_frame = message.pop('_follow_frame', None)
                scan = message.pop('_scan', None)
                if follow_frame is not None and self.follow.ready and self.follow.ws is not None:
                    self.follow.ready = False  # o próximo só quando ele pedir (follow_ready)
                    await self.send_follower(follow_frame)

                # NAVEGAÇÃO AUTÔNOMA
                if self.autonomous_mode and self.robot.is_connected():
                    obstacles = merge_obstacles(message.get('ground_obstacles'), message.get('height_obstacles'))
                    direction, speed, nav_info = self.navigator.decide_movement(obstacles)

                    if direction == 'stop' or speed <= 0:
                        self.robot.move('stop', 0)
                        self.robot_moving = False
                    else:
                        self.robot.move(direction, speed)
                        self.robot_moving = True

                    self.last_navigation = {
                        'active': True,
                        'direction': direction,
                        'speed': speed,
                        'info': nav_info,
                        'detection': {
                            'mode': nav_info['state'],
                            'sensor': obstacles.get('sensor') if obstacles else None,
                            'obstacles': {k: obstacles[k] for k in ('left', 'center', 'right')} if obstacles else None,
                            'distances': obstacles['distances'] if obstacles else None,
                        },
                        'reason': nav_info['state'],
                    }
                    message['navigation'] = self.last_navigation
                    message['navigation_status'] = self.last_navigation
                elif self.last_navigation:
                    self.last_navigation = None
                    message['navigation_status'] = {'active': False}

                # SEGUIR PESSOA ("José, me siga")
                if self.follow.enabled and not self.autonomous_mode:
                    self.follow_step(message, scan)
                if self.follow.connected or self.follow.viewers:
                    block, image = self.follow.ui_block(time.monotonic())
                    message['person_follow'] = block
                    if image is not None:
                        message['follow_image'] = image

                message['robot_moving'] = self.robot_moving
                await self.send_to_all(message)

                elapsed = loop.time() - loop_start
                await asyncio.sleep(max(0.01, 0.1 - elapsed))

            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"❌ Erro no loop de sensores: {e}")
                import traceback
                traceback.print_exc()
                await asyncio.sleep(0.5)

    async def start_server(self, host='127.0.0.1', port=8765, ready=None):
        """Inicia servidor WebSocket"""
        print(f"\n🚀 Iniciando servidor WebSocket em {host}:{port}")
        sensor_task = asyncio.create_task(self.sensor_loop())
        try:
            async with websockets.serve(self.handle_client, host, port, max_size=2**22) as server:
                print("✓ Servidor WebSocket ativo!")
                if ready is not None:
                    ready.set_result(server)
                await asyncio.Future()
        finally:
            self.running = False
            sensor_task.cancel()


async def run_until_signal(server, host, port):
    """Ctrl+C/SIGTERM cancelam o servidor dentro do loop, para as conexões fecharem antes do loop acabar"""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, task.cancel)
        except NotImplementedError:
            pass  # Windows: o Ctrl+C chega como KeyboardInterrupt e é tratado em main()
    try:
        await server.start_server(host, port)
    except asyncio.CancelledError:
        pass


def build_system(args):
    """Monta sensores, robô e servidor a partir das opções de linha de comando"""
    world = None
    camera = realsense = lidar = None
    lidar_kwargs = {'angle_offset_deg': args.lidar_offset, 'flip': args.lidar_flip}

    if args.sim:
        from simulator import SimCamera, SimLidar, SimWorld
        world = SimWorld()
        world.start_realtime()
        lidar = SimLidar(world)
        camera = SimCamera(world)
        camera.lidar = lidar
    else:
        if args.camera == 'auto' or args.camera == 'usb':
            device = args.camera_device
            if device is not None and device.isdigit():
                device = int(device)
            camera = sensors.UsbCamera(device=device, hfov_deg=args.camera_fov)
            if args.camera == 'auto' and device is None and not sensors.find_usb_cameras():
                camera = None

        if args.realsense != 'off':
            # Usa a primeira RealSense conectada (a D435)
            devices = sensors.RealSenseCamera.list_devices()
            if devices:
                name, serial_number = devices[0]
                realsense = sensors.RealSenseCamera(name, serial_number)
            elif args.realsense == 'on':
                realsense = sensors.RealSenseCamera('RealSense')

        if args.lidar != 'none':
            kind, port = args.lidar, args.lidar_port
            if kind == 'auto':
                if port:
                    kind = sensors.probe_lidar_port(port)
                else:
                    kind, port = sensors.autodetect_lidar()
            elif port is None:
                print(f"⚠ --lidar {kind} precisa de --lidar-port; procurando automaticamente")
                _, port = sensors.autodetect_lidar()
            if kind and port:
                if args.lidar_baud:
                    lidar_kwargs['baudrate'] = args.lidar_baud
                lidar = sensors.make_lidar(kind, port, **lidar_kwargs)
            else:
                print("⚠ Nenhum LiDAR 2D encontrado")

    sensor_manager = SensorManager(camera, realsense, lidar)
    robot = RobotController(sim_world=world)
    if lidar is not None and lidar.port and lidar.port != 'SIM':
        robot.reserved_ports.add(lidar.port)
    follow = person_follow.FollowSession(
        follow_params(args),
        camera=args.follow_camera,
        extrinsics={'camera_height_above_lidar_m': args.camera_height_above_lidar,
                    'camera_forward_of_lidar_m': args.camera_forward_of_lidar},
    )
    server = WebSocketServer(robot, sensor_manager, ObstacleDetector(), AutonomousNavigator(), follow)
    if args.sim:
        server.persist_calibration = False  # mexer na calibração do simulador não toca no arquivo do robô
        server.default_calibration = kinematics.Calibration
    return server, world


def follow_params(args):
    params = person_follow.FollowParams(desired_distance=args.follow_distance, turn_rate_deg_s=follow_turn_rate(args),
                                        min_person_distance=args.follow_min_distance,
                                        forward_speed_m_s=follow_forward_speed(args))
    if params.desired_distance > args.follow_distance:
        print(f"⚠ --follow-distance {args.follow_distance} m fica dentro da zona de segurança: "
              f"usando {params.desired_distance:.2f} m")
    return params


def follow_forward_speed(args):
    """m/s andando para frente no nível máximo do 'me siga' (80): o informado, ou o do simulador"""
    if args.follow_speed:
        return args.follow_speed
    if args.sim:
        from simulator import LEVEL60_LINEAR_SPEED
        return LEVEL60_LINEAR_SPEED * 80 / 60
    return person_follow.FollowParams.forward_speed_m_s


def follow_turn_rate(args):
    """Quantos graus por segundo o robô gira no nível 60: o informado, ou o do simulador, ou o do robô real
    (VOICE_MOVES: \"gira\" dá uma volta em 4 s)"""
    if args.follow_turn_rate:
        return args.follow_turn_rate
    if args.sim:
        from simulator import LEVEL60_ANGULAR_SPEED
        return math.degrees(LEVEL60_ANGULAR_SPEED)
    return 360.0 / VOICE_MOVES['gira'][1]


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Backend do robô RAS (WebSocket na porta 8765)")
    parser.add_argument('--sim', action='store_true', help="simula robô, Arduino, câmera e LiDAR")
    parser.add_argument('--host', default='127.0.0.1', help="use 0.0.0.0 para acessar de outro aparelho (tablet)")
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--camera', choices=['auto', 'usb', 'none'], default='auto',
                        help="câmera RGB principal (C270)")
    parser.add_argument('--camera-device', help="ex.: /dev/video2 ou 2 (padrão: procura a C270)")
    parser.add_argument('--camera-fov', type=float, default=60.0, help="campo de visão horizontal em graus")
    parser.add_argument('--realsense', choices=['auto', 'on', 'off'], default='auto',
                        help="câmera de profundidade RealSense D435")
    parser.add_argument('--lidar', choices=['auto', 'ld06', 'rplidar', 'rplidar-c1', 'none'], default='auto')
    parser.add_argument('--lidar-port', help="ex.: /dev/ttyUSB1")
    parser.add_argument('--lidar-baud', type=int)
    parser.add_argument('--lidar-offset', type=float, default=0.0,
                        help="graus para alinhar o 0° do LiDAR com a frente do robô")
    parser.add_argument('--lidar-flip', action='store_true', help="LiDAR montado de cabeça para baixo")
    parser.add_argument('--no-auto-connect', action='store_true',
                        help="não conecta o Arduino sozinho ao iniciar (no --sim, o simulado; no real, se houver uma única porta)")
    follow = parser.add_argument_group('seguir pessoa ("José, me siga", com o verpessoa: ./start.sh --seguir)')
    follow.add_argument('--follow-camera', choices=['auto', 'camera', 'realsense'], default='auto',
                        help="câmera usada para reconhecer a pessoa: auto = a C270 (com o LiDAR), senão a D435 "
                             "(com a profundidade); realsense = sempre a D435")
    follow.add_argument('--follow-distance', type=float, default=1.2, help="distância (m) em que o robô para da pessoa")
    follow.add_argument('--follow-min-distance', type=float, default=1.0,
                        help="o robô nunca chega mais perto que isso (m) de nenhuma pessoa, a seguida ou outra")
    follow.add_argument('--follow-speed', type=float,
                        help="m/s que o robô anda para frente no nível 80 (padrão: 0,25 no robô, o do simulador no "
                             "--sim); serve para descontar o atraso da imagem")
    follow.add_argument('--follow-turn-rate', type=float,
                        help="graus/s que o robô gira no nível 60 (padrão: 90 no robô, o do simulador no --sim)")
    follow.add_argument('--camera-height-above-lidar', type=float, default=0.0,
                        help="altura (m) da câmera acima do plano do LiDAR, para projetar o LiDAR na imagem")
    follow.add_argument('--camera-forward-of-lidar', type=float, default=0.0,
                        help="quanto (m) a câmera está à frente do centro do LiDAR")
    return parser.parse_args(argv)


def main(argv=None):
    """Função principal"""
    args = parse_args(argv)
    print("\n" + "="*70)
    print("  SISTEMA DE NAVEGAÇÃO AUTÔNOMA - ROBÔ TRI-OMNI (RAS 2.0)")
    print("  " + ("MODO SIMULAÇÃO" if args.sim else "C270 + D435 + LiDAR 2D"))
    print("="*70)

    # SIGTERM (ex.: start.sh encerrando) vira Ctrl+C, para sempre parar os motores ao sair
    signal.signal(signal.SIGTERM, signal.default_int_handler)

    server, world = build_system(args)
    server.sensors.start()
    if not args.no_auto_connect:
        if args.sim:
            server.robot.connect(SIM_PORT)
        else:
            # Quem controla só pelo celular não tem como clicar em "Conectar": se houver
            # uma única porta serial (fora a do LiDAR), é o Arduino
            ports = server.robot.get_available_ports()
            if len(ports) == 1:
                print(f"🔌 Uma única porta serial ({ports[0]}): conectando ao Arduino")
                server.robot.connect(ports[0])
            elif len(ports) > 1:
                print(f"⚠ Várias portas seriais ({', '.join(ports)}): escolha a do Arduino no painel")

    try:
        print(f"\n{'='*70}")
        print("✓ Sistema pronto para uso!")
        print("  - Interface: http://localhost:8080")
        print("  - Use os controles para mover o robô manualmente")
        print("  - Ative o modo autônomo para navegação com desvio")
        print(f"{'='*70}\n")
        asyncio.run(run_until_signal(server, args.host, args.port))
        print("\n\n⚠️  Interrompido pelo usuário")
    except KeyboardInterrupt:
        print("\n\n⚠️  Interrompido pelo usuário")
    finally:
        print("\n🧹 Limpando recursos...")
        if server.robot.is_connected():
            server.robot.move('stop', 0)
        server.sensors.stop()
        if world:
            world.stop_realtime()
        print("✓ Sistema encerrado\n")


if __name__ == "__main__":
    main()
