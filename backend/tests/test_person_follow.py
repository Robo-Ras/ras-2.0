"""
"José, me siga": controlador (sem hardware) e o backend no --sim com um verpessoa de mentira.

O FakeFollower faz o papel do processo do verpessoa (person_following.ras.bridge): conversa pelo mesmo protocolo
(follow_hello / follow_ready / follow_frame / follow_command / follow_observation), mas em vez de YOLO + ReID
calcula onde está a "pessoa" (o cilindro azul do simulador) a partir da pose do robô simulado.
"""

import asyncio
import base64
import json
import math
import os
import sys
import tempfile
import unittest

import cv2
import numpy as np
import websockets

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import kinematics  # noqa: E402
import person_follow as pf  # noqa: E402
import robot_autonomous_control as rac  # noqa: E402

PERSON = (2.9, 2.6)  # o cilindro azul ("pessoa") do SimWorld
PERSON_RADIUS = 0.18


def obs(t, state='TRACKING', bearing_deg=0.0, distance=2.0, confirmed=True):
    target = {'bearing_rad': math.radians(bearing_deg), 'distance_m': distance} if confirmed else None
    return pf.FollowObservation({'frame_id': 1, 'capture_ns': int(t * 1e9), 'state': state,
                                 'confirmed': confirmed, 'target': target})


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.c = pf.FollowController(pf.FollowParams(turn_rate_deg_s=90.0))

    def test_vira_primeiro_para_a_pessoa_em_pulsos(self):
        direction, level, _ = self.c.decide(10.0, obs(9.9, bearing_deg=30))
        self.assertEqual(direction, 'rotate_left')  # positivo = esquerda
        self.assertEqual(level, 60)
        self.assertAlmostEqual(self.c.turn_until, 10.0 + 30 / 90, places=3)
        self.assertEqual(self.c.decide(10.2, obs(9.9, bearing_deg=30))[0], 'rotate_left')  # ainda no pulso
        # acabou o pulso: para e só confia em imagem tirada depois de parar
        self.assertEqual(self.c.decide(10.4, obs(10.1, bearing_deg=30))[0:3:2], ('stop', 'conferindo depois do giro'))
        self.assertEqual(self.c.decide(10.9, obs(10.6, bearing_deg=-20))[0], 'rotate_right')

    def test_anda_ate_a_distancia_com_histerese(self):
        p = self.c.p
        direction, level, _ = self.c.decide(1.0, obs(0.9, distance=3.5))
        self.assertEqual(direction, 'forward')
        self.assertEqual(level, p.forward_level_max)  # longe: mais rápido
        direction, level, _ = self.c.decide(1.1, obs(1.0, distance=1.35))
        self.assertEqual(direction, 'forward')  # já andando: vai até a distância desejada
        self.assertLess(level, 63)  # perto: devagar
        self.assertEqual(self.c.decide(1.2, obs(1.1, distance=1.15))[0], 'stop')
        # parado, só volta a andar quando ela se afasta mais que a tolerância
        self.assertEqual(self.c.decide(1.3, obs(1.2, distance=1.4))[0], 'stop')
        self.assertEqual(self.c.decide(1.4, obs(1.3, distance=1.5))[0], 'forward')

    def test_travas_de_seguranca(self):
        self.assertEqual(self.c.decide(5.0, obs(3.5, distance=3.0))[0], 'stop')  # observação velha
        self.assertEqual(self.c.decide(5.0, None)[0], 'stop')
        self.assertEqual(self.c.decide(5.0, obs(4.9, distance=3.0), path_distance=0.3)[0], 'stop')  # obstáculo
        self.assertEqual(self.c.decide(5.0, obs(4.9, distance=None))[0], 'stop')  # sem distância não avança
        # não confirmada (outra pessoa parecida, adquirindo): não anda
        self.assertEqual(self.c.decide(5.0, obs(4.9, state='ACQUIRING', confirmed=False))[0], 'stop')

    def test_procura_para_o_lado_em_que_ela_sumiu(self):
        self.c.decide(1.0, obs(0.9, bearing_deg=10, distance=1.3))  # vista pela última vez à esquerda
        self.c.decide(1.1, obs(1.0, bearing_deg=20, distance=1.3))  # vira um pulso para ela
        t, turned = 2.0, 0
        for _ in range(20):
            direction, _, reason = self.c.decide(t, obs(t - 0.05, state='SEARCHING', confirmed=False))
            if direction == 'rotate_left':
                turned += 1
                t = self.c.turn_until + 0.5  # espera o pulso acabar e chegar uma imagem nova
            else:
                t += 0.2
        self.assertEqual(turned, 6)  # 180° em passos de 30°, e então espera
        self.assertEqual(reason, 'esperando a pessoa voltar')

    def test_achou_durante_a_procura_confere_antes_de_virar(self):
        self.c.decide(1.0, obs(0.9, bearing_deg=-25, distance=2.0))
        t = self.c.turn_until + 0.5
        self.assertEqual(self.c.decide(t, obs(t - 0.05, state='SEARCHING', confirmed=False))[0], 'rotate_right')
        t = self.c.turn_until + 0.5
        self.assertEqual(self.c.decide(t, obs(t - 0.05, bearing_deg=10))[0:3:2], ('stop', 'achei, conferindo'))
        self.assertEqual(self.c.decide(t + 0.3, obs(t + 0.25, bearing_deg=5, distance=2.0))[0], 'forward')

    def test_nunca_chega_a_menos_de_1_m_de_outra_pessoa(self):
        other = {'target': False, 'distance': 1.05, 'lidar_now': None}
        direction, _, reason = self.c.decide(5.0, obs(4.9, distance=3.0), people=[other])
        self.assertEqual(direction, 'stop')
        self.assertIn('outra pessoa a 1.05 m', reason)
        # mais longe que 1 m + folga: segue normalmente
        other['distance'] = 1.5
        self.assertEqual(self.c.decide(5.1, obs(5.0, distance=3.0), people=[other])[0], 'forward')
        # o LiDAR atual vê a outra pessoa mais perto do que a imagem (atrasada) dizia
        other['lidar_now'] = 0.95
        self.assertEqual(self.c.decide(5.2, obs(5.1, distance=3.0), people=[other])[0], 'stop')
        self.assertAlmostEqual(self.c.clearance, 0.95)

    def test_pessoa_seguida_mais_perto_pelo_lidar_atual(self):
        target = {'target': True, 'distance': 2.0, 'lidar_now': 1.02}
        direction, _, reason = self.c.decide(5.0, obs(4.9, distance=2.0), people=[target])
        self.assertEqual(direction, 'stop')
        self.assertIn('pessoa a 1.02 m', reason)

    def test_algo_entre_o_robo_e_a_pessoa_seguida(self):
        # a visão diz 2,2 m; o LiDAR na mesma direção vê algo a 1,3 m (outra pessoa na frente dela): pode andar
        target = {'target': True, 'distance': 2.2, 'lidar_now': 1.3}
        self.assertEqual(self.c.decide(5.0, obs(4.9, distance=2.2), people=[target])[0], 'forward')
        target['lidar_now'] = 1.05  # ...mas não até entrar na zona dessa outra coisa
        direction, _, reason = self.c.decide(5.1, obs(5.0, distance=2.2), people=[target])
        self.assertEqual(direction, 'stop')
        self.assertIn('algo entre o robô e a pessoa a 1.05 m', reason)

    def test_desconta_o_que_andou_desde_a_foto(self):
        c = pf.FollowController(pf.FollowParams(forward_speed_m_s=0.5, max_age_s=2.0))
        self.assertEqual(c.decide(10.0, obs(10.0, distance=1.55))[0], 'forward')
        # 1 s depois, a mesma foto: andou até ~0,4 m (nível baixo), então ela está a ~1,2 m, não 1,55
        self.assertGreater(c.travelled_since(11.0, 10.0), 0.3)
        self.assertEqual(c.decide(11.0, obs(10.0, distance=1.55))[0], 'stop')
        self.assertEqual(c.travelled_since(11.1, 10.0), 0.0)  # parado: não desconta nada

    def test_distancia_desejada_nunca_dentro_da_zona(self):
        p = pf.FollowParams(desired_distance=0.6)
        self.assertAlmostEqual(p.desired_distance, p.min_person_distance + p.person_margin)
        c = pf.FollowController(p)
        self.assertEqual(c.decide(1.0, obs(0.9, distance=1.05))[0], 'stop')

    def test_sumiu_no_meio_da_imagem_nao_gira(self):
        self.c.decide(1.0, obs(0.9, bearing_deg=3, distance=1.3))
        direction, _, reason = self.c.decide(1.5, obs(1.4, state='TEMPORARILY_LOST', confirmed=False))
        self.assertEqual((direction, reason), ('stop', 'esperando a pessoa voltar'))


class PeopleTest(unittest.TestCase):
    INTR = {'fx': 500.0, 'fy': 500.0, 'cx': 320.0, 'cy': 240.0}

    def test_todas_as_pessoas_com_angulo_e_lidar_atual(self):
        raw = {'confirmed': True, 'track_id': 3, 'target': {'bbox': [300, 100, 340, 400], 'distance_m': 2.0},
               'candidates': [
                   {'track_id': 3, 'bbox': [300, 100, 340, 400], 'distance_m': 2.0, 'target': True},
                   {'track_id': 7, 'bbox': [20, 120, 100, 380], 'distance_m': None, 'target': False},
               ]}
        angles = np.radians(np.arange(-180, 180, 0.5))
        ranges = np.full(angles.shape, 4.0)
        ranges[np.abs(angles - math.atan2(320 - 60, 500)) < math.radians(1)] = 1.3  # pernas da outra pessoa
        people = pf.people_in_view(raw, self.INTR, 480, (angles, ranges))
        self.assertEqual(len(people), 2)  # a travada não é contada duas vezes
        target, other = people
        self.assertTrue(target['target'])
        self.assertAlmostEqual(target['bearing'], 0.0, places=6)
        self.assertEqual(target['lidar_now'], 4.0)
        self.assertGreater(other['bearing'], 0)  # caixa do lado esquerdo da imagem = esquerda do robô
        self.assertEqual(other['lidar_now'], 1.3)
        self.assertEqual(other['source'], 'tamanho da caixa')
        self.assertAlmostEqual(other['distance'], 500 * 1.7 / 260)
        self.assertEqual(pf.person_clearance(other), 1.3)

    def test_caixa_cortada_embaixo_conta_como_perto(self):
        distance, source = pf.box_distance([100, 50, 300, 479], self.INTR, 480, 1.7)
        self.assertEqual((distance, source), (0.0, 'caixa cortada'))

    def test_travada_sem_candidatos_ainda_entra(self):
        raw = {'confirmed': True, 'target': {'bbox': [300, 100, 340, 400], 'distance_m': 1.8}, 'candidates': []}
        people = pf.people_in_view(raw, self.INTR, 480)
        self.assertEqual([(p['target'], p['distance'], p['lidar_now']) for p in people], [(True, 1.8, None)])


class FrameTest(unittest.TestCase):
    def test_quadro_tem_imagem_crua_intrinsecos_e_lidar_da_frente(self):
        class Cam:
            hfov_deg = 60.0

        session = pf.FollowSession(clock=lambda: 12.5)
        color = np.full((480, 640, 3), 90, np.uint8)
        angles = np.radians(np.arange(-180, 180, 1.0))
        ranges = np.full(angles.shape, 2.0)
        ranges[10] = 0.0  # inválido
        msg = session.build_frame({'camera': {'camera': Cam(), 'color': color, 'depth': None}}, (angles, ranges))
        self.assertEqual((msg['type'], msg['camera'], msg['width'], msg['height']), ('follow_frame', 'camera', 640, 480))
        self.assertEqual(msg['capture_ns'], 12_500_000_000)
        self.assertAlmostEqual(msg['intrinsics']['fx'], 320 / math.tan(math.radians(30)), places=3)
        image = cv2.imdecode(np.frombuffer(base64.b64decode(msg['jpeg']), np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(image.shape, (480, 640, 3))
        self.assertLessEqual(max(abs(a) for a in msg['scan']['angles']), math.radians(45) + 1e-3)  # 30° + margem
        self.assertNotIn('depth_png', msg)

    def test_profundidade_vai_em_milimetros_sem_perda(self):
        class Intr:
            fx, fy, ppx, ppy = 600.0, 601.0, 321.0, 239.0

        class D435:
            intrinsics = Intr()

        session = pf.FollowSession(camera='realsense')
        depth = np.full((480, 640), 1.234, np.float32)
        msg = session.build_frame({'camera': {'camera': object(), 'color': np.zeros((480, 640, 3), np.uint8), 'depth': None},
                                   'realsense': {'camera': D435(), 'color': np.zeros((480, 640, 3), np.uint8),
                                                 'depth': depth}}, None)
        self.assertEqual(msg['camera'], 'realsense')
        self.assertEqual(msg['intrinsics'], {'fx': 600.0, 'fy': 601.0, 'cx': 321.0, 'cy': 239.0})
        mm = cv2.imdecode(np.frombuffer(base64.b64decode(msg['depth_png']), np.uint8), cv2.IMREAD_UNCHANGED)
        self.assertEqual(mm.dtype, np.uint16)
        self.assertEqual(int(mm[100, 100]), 1234)


class FakeFollower:
    """Faz o papel do verpessoa no simulador: a 'pessoa' é o cilindro azul do SimWorld"""

    def __init__(self, world, hfov_deg=60.0, processing_s=0.15, visible=True, others=()):
        self.world = world
        self.others = list(others)  # outras pessoas (x, y): aparecem como candidatos, não como alvo
        self.half_fov = math.radians(hfov_deg / 2)
        self.processing_s = processing_s
        self.visible = visible
        self.frames = []
        self.commands = []
        self.frozen = False  # True: para de responder (inferência travada)
        self.generation = 0
        self.locked = False

    def truth(self, person=PERSON):
        x, y, theta = self.world.pose()
        dx, dy = person[0] - x, person[1] - y
        bearing = math.atan2(math.sin(math.atan2(dy, dx) - theta), math.cos(math.atan2(dy, dx) - theta))
        return bearing, math.hypot(dx, dy) - PERSON_RADIUS

    async def run(self, port):
        async with websockets.connect(f'ws://127.0.0.1:{port}', max_size=2**24) as ws:
            self.ws = ws
            await ws.send(json.dumps({'type': 'follow_hello', 'protocol': pf.FOLLOW_PROTOCOL, 'name': 'fake',
                                      'device': 'teste', 'models': 'oráculo do simulador'}))
            await ws.send(json.dumps({'type': 'follow_ready'}))
            pending = []
            async for raw in ws:
                message = json.loads(raw)
                if message.get('type') == 'follow_command':
                    self.commands.append(message)
                    pending.append(message)
                    continue
                if message.get('type') != 'follow_frame':
                    continue
                self.frames.append(message)
                bearing, distance = self.truth()
                await asyncio.sleep(self.processing_s)
                if self.frozen:
                    continue
                in_view = self.visible and abs(bearing) < self.half_fov
                results = []
                for command in pending:
                    if command['action'] == 'lock':
                        if in_view:
                            self.generation += 1
                            self.locked = True
                        results.append({'id': command['id'], 'applied': in_view,
                                        'reason': 'OK' if in_view else 'NO_CANDIDATE',
                                        'target_generation': self.generation if in_view else None})
                    else:
                        self.locked = False
                        results.append({'id': command['id'], 'applied': True, 'reason': 'OK', 'target_generation': None})
                pending.clear()
                state = ('TRACKING' if in_view else 'SEARCHING') if self.locked else 'NO_TARGET'
                target = None
                fx, cx = message['intrinsics']['fx'], message['intrinsics']['cx']

                def box(b):
                    u = cx - fx * math.tan(b)
                    return [int(u - 40), 100, int(u + 40), 400]
                candidates = []
                if state == 'TRACKING':
                    target = {'bbox': box(bearing), 'bearing_rad': bearing,
                              'distance_m': distance, 'distance_source': 'oracle'}
                    candidates.append({'track_id': 1, 'bbox': target['bbox'], 'distance_m': distance, 'target': True})
                for i, person in enumerate(self.others):
                    b, d = self.truth(person)
                    if abs(b) < self.half_fov:
                        candidates.append({'track_id': 10 + i, 'bbox': box(b), 'distance_m': d, 'target': False})
                await ws.send(json.dumps({
                    'type': 'follow_observation', 'frame_id': message['frame_id'], 'capture_ns': message['capture_ns'],
                    'state': state, 'confirmed': state == 'TRACKING', 'target_generation': self.generation or None,
                    'target': target, 'candidates': candidates, 'command_results': results, 'processing_ms': 150.0,
                }))
                await ws.send(json.dumps({'type': 'follow_ready'}))


class Client:
    def __init__(self, ws):
        self.ws = ws

    async def send(self, **message):
        await self.ws.send(json.dumps(message))

    async def wait_for(self, msg_type, predicate=lambda m: True, timeout=10):
        async def loop():
            while True:
                message = json.loads(await self.ws.recv())
                if message.get('type') == msg_type and predicate(message):
                    return message
        return await asyncio.wait_for(loop(), timeout)


class FollowServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._cal_dir = tempfile.TemporaryDirectory()
        self._cal_file = kinematics.CALIBRATION_FILE
        kinematics.CALIBRATION_FILE = os.path.join(self._cal_dir.name, 'calibracao.json')
        self.server, self.world = rac.build_system(rac.parse_args(['--sim']))
        self.server.sensors.start()
        self.server.robot.connect(rac.SIM_PORT)
        ready = asyncio.get_running_loop().create_future()
        self.task = asyncio.create_task(self.server.start_server('127.0.0.1', 0, ready))
        self.port = (await ready).sockets[0].getsockname()[1]
        self.follower_task = None

    async def asyncTearDown(self):
        if self.follower_task:
            self.follower_task.cancel()
            await asyncio.gather(self.follower_task, return_exceptions=True)
        kinematics.CALIBRATION_FILE = self._cal_file
        self._cal_dir.cleanup()
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.server.sensors.stop()
        self.server.executor.shutdown(wait=True)
        self.world.stop_realtime()

    def connect(self):
        return websockets.connect(f'ws://127.0.0.1:{self.port}', max_size=2**24)

    async def start_follower(self, **kwargs):
        follower = FakeFollower(self.world, **kwargs)
        self.follower_task = asyncio.create_task(follower.run(self.port))
        for _ in range(50):
            if self.server.follow.connected:
                return follower
            await asyncio.sleep(0.05)
        self.fail('o verpessoa de mentira não conectou')

    async def wait_until(self, condition, timeout, step=0.05):
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            if condition():
                return True
            await asyncio.sleep(step)
        return False

    def person_view(self):
        x, y, theta = self.world.pose()
        dx, dy = PERSON[0] - x, PERSON[1] - y
        bearing = math.degrees(math.atan2(math.sin(math.atan2(dy, dx) - theta), math.cos(math.atan2(dy, dx) - theta)))
        return bearing, math.hypot(dx, dy) - PERSON_RADIUS

    async def test_me_siga_vira_anda_e_para_perto_da_pessoa(self):
        # Robô abaixo da pessoa, virado 25° para a esquerda dela: tem que girar à direita e andar ~0,7 m
        self.world.reset(x=2.9, y=0.5, theta=math.radians(115))
        await self.start_follower()
        async with self.connect() as ws:
            c = Client(ws)
            status = await c.wait_for('follow_status', lambda m: m.get('initial'))
            self.assertTrue(status['follower'])
            await c.send(type='voice_command', command='me_segue', text='josé me siga', source='jose')
            ack = await c.wait_for('voice_command', lambda m: m['command'] == 'me_segue')
            self.assertEqual(ack['status'], 'ok')
            self.assertFalse(ack['running'])  # o José volta a ouvir (seguir é um modo, não um movimento curto)
            locked = await c.wait_for('follow_status', lambda m: m.get('event') == 'locked')
            self.assertEqual(locked['target_generation'], 1)

            arrived = await self.wait_until(
                lambda: self.person_view()[1] < 1.2 + 0.25 + 0.1 and self.world.wheels == (0, 0, 0)
                and self.server.follow.action['reason'] == 'na distância', timeout=40)
            bearing, distance = self.person_view()
            self.assertTrue(arrived, f'não chegou: ângulo {bearing:.0f}°, distância {distance:.2f} m, '
                                     f'{self.server.follow.action}')
            self.assertLess(abs(bearing), 15)
            self.assertGreater(distance, 1.0)
            self.assertEqual(self.world.collisions, 0)
            data = await c.wait_for('sensor_data', lambda m: 'person_follow' in m)
            block = data['person_follow']
            self.assertTrue(block['enabled'])
            self.assertEqual(block['state'], 'TRACKING')
            self.assertEqual(block['target_generation'], 1)

            # "pare": larga a pessoa e o verpessoa recebe o clear
            await c.send(type='voice_command', command='parar', text='pare')
            await c.wait_for('follow_status', lambda m: m.get('event') == 'voice_stop')
            self.assertFalse(self.server.follow.enabled)

    async def test_nao_chega_a_menos_de_1_m_de_outra_pessoa_no_caminho(self):
        # Outra pessoa entre o robô e a pessoa seguida, um pouco para o lado: o robô para antes de 1 m dela
        other = (2.65, 1.6)
        self.world.cylinders.append((other, PERSON_RADIUS, 1.7, (40, 40, 40)))
        self.world._build_segments()
        self.world.reset(x=2.9, y=0.2, theta=math.radians(90))
        follower = await self.start_follower(others=[other])
        closest = []

        async with self.connect() as ws:
            c = Client(ws)
            await c.send(type='voice_command', command='me_segue', text='josé me siga', source='jose')
            await c.wait_for('follow_status', lambda m: m.get('event') == 'locked')
            stopped = await self.wait_until(
                lambda: closest.append(follower.truth(other)[1]) or (
                    'outra pessoa' in self.server.follow.action['reason'] and self.world.wheels == (0, 0, 0)),
                timeout=20)
            self.assertTrue(stopped, f'não parou pela outra pessoa: {self.server.follow.action}')
            await asyncio.sleep(1.5)  # e continua parado
            closest.append(follower.truth(other)[1])
            self.assertEqual(self.world.wheels, (0, 0, 0))
            self.assertGreater(min(closest), 1.0)
            self.assertGreater(follower.truth()[1], 1.0)
            self.assertEqual(self.world.collisions, 0)

    async def test_sem_ninguem_na_frente_nao_trava(self):
        await self.start_follower(visible=False)
        async with self.connect() as ws:
            c = Client(ws)
            await c.send(type='follow', action='start', move=True)
            status = await c.wait_for('follow_status', lambda m: m.get('event') == 'no_person')
            self.assertEqual(status['reason'], 'NO_CANDIDATE')
            self.assertFalse(status['enabled'])
            self.assertEqual(self.world.wheels, (0, 0, 0))

    async def test_para_se_o_verpessoa_cair_ou_travar(self):
        self.world.reset(x=2.9, y=0.3, theta=math.radians(90))  # pessoa bem à frente, a ~2 m
        follower = await self.start_follower()
        async with self.connect() as ws:
            c = Client(ws)
            await c.send(type='follow', action='start', move=True)
            await c.wait_for('follow_status', lambda m: m.get('event') == 'locked')
            self.assertTrue(await self.wait_until(lambda: self.world.wheels != (0, 0, 0), timeout=5))
            # inferência travou: sem observação nova por mais de max_age_s, para sozinho
            follower.frozen = True
            self.assertTrue(await self.wait_until(lambda: self.world.wheels == (0, 0, 0), timeout=2.0))
            self.assertEqual(self.server.follow.action['reason'], 'sem imagem recente')
            # processo caiu: larga a pessoa e avisa a tela
            self.follower_task.cancel()
            status = await c.wait_for('follow_status', lambda m: m.get('event') == 'follower_offline')
            self.assertFalse(status['enabled'])
            self.assertFalse(status['follower'])

    async def test_controle_manual_assume_e_so_travar_nao_anda(self):
        self.world.reset(x=2.9, y=0.3, theta=math.radians(90))
        follower = await self.start_follower()
        async with self.connect() as ws:
            c = Client(ws)
            await c.send(type='follow', action='start', move=False)  # só travar e mostrar
            await c.wait_for('follow_status', lambda m: m.get('event') == 'locked')
            await asyncio.sleep(1.0)
            self.assertEqual(self.world.wheels, (0, 0, 0))
            self.assertIn('só travando', self.server.follow.action['reason'])
            await c.send(type='drive', key=8, speed=60)  # tecla do painel: o manual assume
            await c.wait_for('follow_status', lambda m: m.get('event') == 'manual')
            self.assertFalse(self.server.follow.enabled)
            self.assertTrue(await self.wait_until(lambda: follower.commands and follower.commands[-1]['action'] == 'clear',
                                                  timeout=2))

    async def test_tela_ver_pessoa_recebe_imagem_analisada_sem_seguir(self):
        follower = await self.start_follower()
        async with self.connect() as ws:
            c = Client(ws)
            await c.send(type='set_lite', enabled=True)
            await c.send(type='follow_view', enabled=True)
            data = await c.wait_for('sensor_data', lambda m: 'follow_image' in m)
            self.assertNotIn('camera_image', data)  # modo leve
            self.assertEqual(data['person_follow']['state'], 'NO_TARGET')
            self.assertEqual((data['person_follow']['width'], data['person_follow']['height']), (640, 480))
            image = cv2.imdecode(np.frombuffer(base64.b64decode(data['follow_image']), np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(image.shape[:2], (480, 640))
            # um quadro por vez: o próximo só depois do follow_ready
            self.assertTrue(all(b['frame_id'] > a['frame_id'] for a, b in zip(follower.frames, follower.frames[1:])))
            self.assertIn('scan', follower.frames[0])
            await c.send(type='follow_view', enabled=False)
            await asyncio.sleep(0.5)
            count = len(follower.frames)
            await asyncio.sleep(0.6)
            self.assertLessEqual(len(follower.frames), count + 1)  # ninguém vendo nem seguindo: para de mandar


if __name__ == '__main__':
    unittest.main()
