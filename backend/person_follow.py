"""
Seguir uma pessoa ("José, me siga") com a percepção do projeto verpessoa.

Quem reconhece a pessoa é o processo do verpessoa (`python -m person_following.ras.bridge`): YOLO + ByteTrack +
OSNet ReID, com galeria de aparências (frente e costas) e a máquina de estados NO_TARGET → TRACKING → SEARCHING →
LOST. Ele se conecta neste backend como mais um cliente WebSocket (igual ao José), recebe a imagem da câmera e o
LiDAR só quando está livre (`follow_ready`) e devolve onde está a pessoa travada (`follow_observation`).

Aqui fica só o que mexe no robô, que é do backend: o controlador (`FollowController`) e as travas de segurança.

    câmera + LiDAR ──follow_frame──▶ verpessoa ──follow_observation──▶ FollowController ──▶ Arduino
                                     (identidade)                        (gira / anda / para)

Travas (as mesmas ideias do perfil Nav2 do verpessoa, adaptadas a este robô sem odometria):
  - observação mais velha que `max_age_s` (inferência travou, processo caiu): para;
  - pessoa não confirmada (perdida, procurando, outra pessoa parecida): não anda para frente;
  - algo no corredor à frente a menos de `stop_distance` (LiDAR/D435): não anda (como o Collision Monitor);
  - sem distância medida (LiDAR não pegou a pessoa): só gira para ela, não avança.

Como a percepção roda a ~2-5 quadros/s na CPU, o giro é feito em PULSOS: gira o ângulo estimado, para, espera uma
imagem tirada DEPOIS de parar e só então corrige de novo. Girar direto com imagem atrasada faz o robô passar do ponto.
"""

import base64
import math
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass

import cv2
import numpy as np

FOLLOW_PROTOCOL = 1
# Estados da máquina do verpessoa (person_following.core.models.domain.TargetState)
TRACKING = 'TRACKING'
LOST_STATES = ('TEMPORARILY_LOST', 'SEARCHING')
STOP = 'stop'
DIRECTION_LABEL = {'forward': 'para frente', 'rotate_left': 'girar à esquerda', 'rotate_right': 'girar à direita',
                   'stop': 'parado'}


@dataclass
class FollowParams:
    """Parâmetros do 'me siga'. Os de giro dependem do robô: calibre no robô real (veja COMO_RODAR.md)."""

    desired_distance: float = 1.2  # m: para a esta distância da pessoa (o mesmo do following_nav2.yaml do verpessoa)
    distance_tolerance: float = 0.25  # m: só volta a andar quando ela se afasta mais que isso
    turn_start_deg: float = 12.0  # pessoa mais para o lado que isso: gira para ela (antes de andar)
    turn_rate_deg_s: float = 90.0  # quanto o robô gira por segundo no nível `turn_level` (simulador: ~40)
    min_pulse_s: float = 0.15
    max_pulse_s: float = 0.6
    settle_s: float = 0.15  # depois de um giro, só vale imagem tirada este tempo depois de parar
    turn_level: int = 60
    forward_level_min: int = 60
    forward_level_max: int = 80
    far_distance: float = 3.0  # m: a partir daqui anda no forward_level_max
    max_age_s: float = 1.0  # observação mais velha que isso: para (como o nav2.target_freshness_s)
    stop_distance: float = 0.45  # m: obstáculo no corredor à frente mais perto que isso: não anda
    search_step_deg: float = 30.0  # procura: gira de meio em meio campo de visão para o lado em que ela sumiu
    search_max_deg: float = 180.0  # 0 desliga a procura
    search_edge_deg: float = 15.0  # só procura se ela sumiu pela borda da imagem (|ângulo| maior que isso)


class FollowObservation:
    """O que o verpessoa mandou sobre um quadro (já com o tempo no relógio do backend)."""

    __slots__ = ('frame_id', 'capture_t', 'state', 'confirmed', 'bearing', 'distance', 'raw')

    def __init__(self, data):
        self.raw = data
        self.frame_id = data.get('frame_id')
        capture_ns = data.get('capture_ns')
        self.capture_t = capture_ns / 1e9 if isinstance(capture_ns, (int, float)) else None
        self.state = str(data.get('state', 'NO_TARGET'))
        target = data.get('target') or {}
        self.confirmed = bool(data.get('confirmed')) and self.state == TRACKING and bool(target)
        self.bearing = _finite(target.get('bearing_rad'))
        self.distance = _finite(target.get('distance_m'))
        if self.confirmed and self.bearing is None:
            self.confirmed = False  # sem para onde virar, não tem o que seguir


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


class FollowController:
    """Decide o movimento a cada volta do loop (10 Hz): ('rotate_left'|'rotate_right'|'forward'|'stop', nível, motivo).

    Ângulos: positivo = pessoa à ESQUERDA (a mesma convenção do LiDAR em sensors.py).
    """

    def __init__(self, params=None):
        self.p = params or FollowParams()
        self.reset()

    def reset(self):
        self.turn_direction = None  # pulso de giro em andamento
        self.turn_until = 0.0
        self.look_after = 0.0  # só confia em imagens capturadas depois disso (o robô já tinha parado de girar)
        self.last_bearing = None  # onde a pessoa estava da última vez (para saber por onde ela saiu)
        self.search_direction = None
        self.search_left = 0.0  # graus que ainda pode girar procurando
        self.approaching = False  # histerese: andando até chegar na distância

    def _turn(self, now, direction, degrees, reason):
        pulse = min(self.p.max_pulse_s, max(self.p.min_pulse_s, degrees / self.p.turn_rate_deg_s))
        self.turn_direction = direction
        self.turn_until = now + pulse
        self.approaching = False
        return direction, self.p.turn_level, reason

    def decide(self, now, obs, path_distance=None):
        p = self.p
        # 1) pulso de giro: termina primeiro, depois espera uma imagem nova
        if self.turn_direction is not None:
            if now < self.turn_until:
                return self.turn_direction, p.turn_level, 'girando'
            self.turn_direction = None
            self.look_after = self.turn_until + p.settle_s

        # 2) sem observação recente: para (inferência travou, processo caiu, câmera parou)
        if obs is None or obs.capture_t is None or now - obs.capture_t > p.max_age_s:
            self.approaching = False
            return STOP, 0, 'sem imagem recente'
        if obs.capture_t < self.look_after:
            return STOP, 0, 'conferindo depois do giro'

        # 3) pessoa não confirmada: não anda; se ela saiu pela borda, procura girando para aquele lado
        if not obs.confirmed:
            self.approaching = False
            if obs.state in LOST_STATES:
                return self._search(now)
            return STOP, 0, 'aguardando a pessoa'

        if self.search_direction is not None:
            # achou girando: a imagem é de antes de parar; para e confere de novo
            self.search_direction = None
            self.look_after = now + p.settle_s
            return STOP, 0, 'achei, conferindo'

        bearing, distance = obs.bearing, obs.distance
        self.last_bearing = bearing
        self.search_left = p.search_max_deg

        # 4) primeiro virar de frente para ela (a câmera tem só ~60° de campo de visão)
        if abs(bearing) > math.radians(p.turn_start_deg):
            direction = 'rotate_left' if bearing > 0 else 'rotate_right'
            return self._turn(now, direction, math.degrees(abs(bearing)), 'virando para a pessoa')

        # 5) depois chegar até a distância desejada
        if distance is None:
            self.approaching = False
            return STOP, 0, 'sem distância (LiDAR não pegou a pessoa)'
        start = p.desired_distance + (0.0 if self.approaching else p.distance_tolerance)
        if distance <= start:
            self.approaching = False
            return STOP, 0, 'na distância'
        if path_distance is not None and path_distance < p.stop_distance:
            self.approaching = False
            return STOP, 0, 'obstáculo à frente'
        self.approaching = True
        k = min(1.0, max(0.0, (distance - p.desired_distance) / max(0.1, p.far_distance - p.desired_distance)))
        level = int(round(p.forward_level_min + k * (p.forward_level_max - p.forward_level_min)))
        return 'forward', level, 'indo atrás da pessoa'

    def _search(self, now):
        p = self.p
        if self.search_direction is None:
            if (self.last_bearing is None or abs(self.last_bearing) < math.radians(p.search_edge_deg)
                    or self.search_left <= 0):
                return STOP, 0, 'esperando a pessoa voltar'
            self.search_direction = 'rotate_left' if self.last_bearing > 0 else 'rotate_right'
        if self.search_left <= 0:
            return STOP, 0, 'esperando a pessoa voltar'
        step = min(p.search_step_deg, self.search_left)
        self.search_left -= step
        return self._turn(now, self.search_direction, step, 'procurando')


# ---------------------------------------------------------------------------
# Mensagens para o verpessoa
# ---------------------------------------------------------------------------

def camera_intrinsics(camera, width, height):
    """fx, fy, cx, cy da câmera: os da RealSense quando houver; senão, pinhole pelo campo de visão horizontal."""
    intr = getattr(camera, 'intrinsics', None)
    if intr is not None and getattr(intr, 'fx', None):
        return {'fx': float(intr.fx), 'fy': float(intr.fy), 'cx': float(intr.ppx), 'cy': float(intr.ppy)}
    hfov = math.radians(getattr(camera, 'hfov_deg', 60.0) or 60.0)
    f = (width / 2) / math.tan(hfov / 2)
    return {'fx': f, 'fy': f, 'cx': width / 2, 'cy': height / 2}


def encode_jpeg_b64(image, quality):
    ok, buffer = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise ValueError('falha ao codificar JPEG')
    return base64.b64encode(buffer).decode('ascii')


def encode_depth_b64(depth_m):
    """Profundidade em metros -> PNG 16 bits em milímetros (sem perda), base64."""
    mm = np.nan_to_num(depth_m, nan=0.0, posinf=0.0, neginf=0.0) * 1000.0
    ok, buffer = cv2.imencode('.png', np.clip(mm, 0, 65535).astype(np.uint16))
    if not ok:
        raise ValueError('falha ao codificar a profundidade')
    return base64.b64encode(buffer).decode('ascii')


def scan_for_camera(scan, half_fov_rad, margin_rad=math.radians(15)):
    """Pontos do LiDAR (referencial do robô) que podem cair na imagem: ângulos em rad, distâncias em m."""
    if scan is None:
        return None
    angles, ranges = scan
    keep = (ranges > 0) & np.isfinite(ranges) & (np.abs(angles) <= half_fov_rad + margin_rad)
    return {'angles': np.round(angles[keep], 4).tolist(), 'ranges': np.round(ranges[keep], 3).tolist()}


class FollowSession:
    """Estado do 'me siga' no backend: conexão com o verpessoa, quadros enviados, última observação, modo ligado."""

    FRAMES_KEPT = 8  # imagens já enviadas, para a tela mostrar exatamente o quadro que foi analisado

    def __init__(self, params=None, camera='auto', extrinsics=None, clock=time.monotonic):
        self.params = params or FollowParams()
        self.controller = FollowController(self.params)
        self.camera_choice = camera  # 'auto' (C270, senão D435), 'camera' (C270) ou 'realsense' (D435)
        # Onde fica a câmera em relação ao LiDAR (m): ajuda o verpessoa a projetar o LiDAR na imagem
        self.extrinsics = extrinsics or {'camera_height_above_lidar_m': 0.0, 'camera_forward_of_lidar_m': 0.0}
        self.clock = clock
        self.ws = None
        self.info = {}
        self.ready = False
        self.viewers = set()  # telas que pediram para ver a pessoa (a percepção roda mesmo sem seguir)
        self.enabled = False  # "me siga" ligado
        self.move = True  # False: só trava e mostra, sem andar
        self.observation = None
        self.action = {'direction': STOP, 'level': 0, 'reason': ''}
        self.frames = OrderedDict()
        self.next_frame_id = 1
        self.command_id = 0
        self.pending = {}  # id do comando -> o que foi pedido (para casar com o resultado)
        self.active_lock = None  # o "me siga" em andamento (um resultado antigo não desliga um pedido novo)
        self.locked_generation = None
        self.broadcast_frame_id = None
        self.frame_times = []  # para medir quadros/s da percepção

    # ---- conexão ----

    @property
    def connected(self):
        return self.ws is not None

    def attach(self, ws, info):
        self.ws = ws
        self.info = {k: info[k] for k in ('name', 'version', 'device', 'models') if k in info}
        self.ready = False
        self.observation = None
        self.pending.clear()

    def detach(self):
        self.ws = None
        self.info = {}
        self.ready = False
        self.observation = None
        self.pending.clear()

    def wants_frames(self):
        return self.connected and self.ready and (self.enabled or bool(self.viewers))

    # ---- quadros ----

    def pick_camera(self, frames):
        order = {'camera': ('camera',), 'realsense': ('realsense',)}.get(self.camera_choice, ('camera', 'realsense'))
        for key in order:
            if key in frames:
                return key, frames[key]
        return None, None

    def build_frame(self, frames, scan):
        """Mensagem `follow_frame` com a imagem crua (sem as caixas do YOLO), profundidade e LiDAR. Roda na thread
        de percepção; devolve None se não há câmera."""
        key, data = self.pick_camera(frames)
        if data is None:
            return None
        color, camera = data['color'], data['camera']
        height, width = color.shape[:2]
        intrinsics = camera_intrinsics(camera, width, height)
        frame_id = self.next_frame_id
        self.next_frame_id += 1
        jpeg = encode_jpeg_b64(color, 90)
        message = {
            'type': 'follow_frame', 'protocol': FOLLOW_PROTOCOL, 'frame_id': frame_id,
            'capture_ns': int(self.clock() * 1e9), 'camera': key, 'width': width, 'height': height,
            'intrinsics': intrinsics, 'extrinsics': dict(self.extrinsics), 'jpeg': jpeg,
        }
        if data.get('depth') is not None:
            message['depth_png'] = encode_depth_b64(data['depth'])
        half_fov = math.atan2(width / 2, intrinsics['fx'])
        lidar = scan_for_camera(scan, half_fov)
        if lidar is not None:
            message['scan'] = lidar
        self.frames[frame_id] = (jpeg, width, height)
        while len(self.frames) > self.FRAMES_KEPT:
            self.frames.popitem(last=False)
        return message

    # ---- comandos e observações ----

    def new_command(self, action, **extra):
        self.command_id += 1
        self.pending[self.command_id] = {'action': action, 'id': self.command_id, **extra}
        return {'type': 'follow_command', 'action': action, 'id': self.command_id}

    def handle_observation(self, data):
        """Guarda a observação; devolve [(pedido, resultado)] dos comandos que ela respondeu."""
        obs = FollowObservation(data)
        if obs.capture_t is not None or self.observation is None:
            self.observation = obs
        else:
            # observação sem quadro (só o relógio andou): atualiza o estado mantendo a última imagem
            self.observation.state = obs.state
            self.observation.confirmed = False
            self.observation.raw = {**self.observation.raw, **{k: data[k] for k in ('state', 'target_generation')
                                                                if k in data}, 'confirmed': False, 'target': None}
        if obs.frame_id is not None:
            now = self.clock()
            self.frame_times = [t for t in self.frame_times if now - t < 3.0] + [now]
        answered = []
        for result in data.get('command_results') or []:
            request = self.pending.pop(result.get('id'), None)
            if request is not None:
                answered.append((request, result))
        return answered

    def fps(self):
        if len(self.frame_times) < 2:
            return None
        span = self.frame_times[-1] - self.frame_times[0]
        return round((len(self.frame_times) - 1) / span, 1) if span > 0 else None

    def status_message(self, event=None, **extra):
        message = {'type': 'follow_status', 'follower': self.connected, 'info': self.info,
                   'enabled': self.enabled, 'move': self.move,
                   'state': self.observation.state if self.observation else None}
        if event:
            message['event'] = event
        message.update(extra)
        return message

    def ui_block(self, now):
        """Resumo para a tela 'Ver pessoa' (vai no sensor_data) e, se houver quadro novo, a imagem dele."""
        block = {'follower': self.connected, 'enabled': self.enabled, 'move': self.move,
                 'action': dict(self.action), 'fps': self.fps(), 'params': asdict(self.params)}
        obs = self.observation
        image = None
        if obs is not None:
            raw = obs.raw
            block.update({
                'state': obs.state, 'confirmed': obs.confirmed, 'target_generation': raw.get('target_generation'),
                'identity_score': raw.get('identity_score'), 'match': raw.get('match'), 'target': raw.get('target'),
                'candidates': raw.get('candidates') or [], 'errors': raw.get('errors') or [],
                'processing_ms': raw.get('processing_ms'),
                'age_ms': round((now - obs.capture_t) * 1000) if obs.capture_t is not None else None,
            })
            stored = self.frames.get(obs.frame_id)
            if stored is not None:
                block['frame_id'], block['width'], block['height'] = obs.frame_id, stored[1], stored[2]
                if obs.frame_id != self.broadcast_frame_id:
                    image = stored[0]
                    self.broadcast_frame_id = obs.frame_id
        return block, image
