"""
Sobe o backend em modo --sim e conversa com ele pelo WebSocket,
mandando exatamente as mensagens que o frontend manda
"""

import asyncio
import base64
import json
import math
import os
import sys
import tempfile
import time
import unittest

import cv2
import numpy as np
import websockets

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import kinematics  # noqa: E402
import robot_autonomous_control as rac  # noqa: E402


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


class SimServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # a calibração de teste não pode sobrescrever a do robô de verdade
        self._cal_dir = tempfile.TemporaryDirectory()
        self._cal_file = kinematics.CALIBRATION_FILE
        kinematics.CALIBRATION_FILE = os.path.join(self._cal_dir.name, 'calibracao.json')
        args = rac.parse_args(['--sim'])
        self.server, self.world = rac.build_system(args)
        self.server.sensors.start()
        self.server.robot.connect(rac.SIM_PORT)
        ready = asyncio.get_running_loop().create_future()
        self.task = asyncio.create_task(self.server.start_server('127.0.0.1', 0, ready))
        ws_server = await ready
        self.port = ws_server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        kinematics.CALIBRATION_FILE = self._cal_file
        self._cal_dir.cleanup()
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass
        self.server.sensors.stop()
        self.server.executor.shutdown(wait=True)
        self.world.stop_realtime()

    def connect(self):
        return websockets.connect(f'ws://127.0.0.1:{self.port}', max_size=2**22)

    async def test_initial_state_and_sensor_stream(self):
        async with self.connect() as ws:
            c = Client(ws)
            ports = await c.wait_for('ports_list')
            self.assertIn('SIM', ports['ports'])
            serial_status = await c.wait_for('serial_status')
            self.assertTrue(serial_status['connected'])

            data = await c.wait_for('sensor_data', lambda m: 'camera_image' in m and 'lidar_scan' in m)
            image = cv2.imdecode(np.frombuffer(base64.b64decode(data['camera_image']), np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(image.shape, (480, 640, 3))
            self.assertGreaterEqual(len(data['lidar_scan']['angles']), 300)
            self.assertEqual(len(data['lidar_scan']['angles']), len(data['lidar_scan']['ranges']))
            for sector in ('left', 'center', 'right'):
                self.assertIn(sector, data['ground_obstacles']['distances'])
            self.assertTrue(data['sensors_status']['camera']['online'])
            self.assertTrue(data['sensors_status']['lidar']['online'])
            self.assertFalse(data['sensors_status']['realsense']['online'])
            self.assertEqual(data['tracking_mode'], 'basic')

    async def test_manual_drive_moves_simulated_robot(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            x0, y0, theta = self.world.pose()
            await c.send(type='move', m1=150, m2=0, m3=-150)     # botão "frente"
            moving = await c.wait_for('sensor_data', lambda m: m['robot_moving'])
            self.assertTrue(moving['robot_moving'])
            await asyncio.sleep(0.6)
            await c.send(type='move', m1=0, m2=0, m3=0)
            x1, y1, _ = self.world.pose()
            travelled = math.hypot(x1 - x0, y1 - y0)
            self.assertGreater(travelled, 0.1)
            heading = math.atan2(y1 - y0, x1 - x0)
            self.assertLess(abs(math.atan2(math.sin(heading - theta), math.cos(heading - theta))), 0.2)
            await asyncio.sleep(0.2)
            self.assertEqual(self.world.wheels, (0, 0, 0))

    async def test_autonomous_mode_and_stop(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.send(type='set_autonomous', enabled=True, speed=120)
            status = await c.wait_for('autonomous_status', lambda m: m['enabled'])
            self.assertTrue(status['enabled'])
            nav = await c.wait_for('sensor_data', lambda m: m.get('navigation_status', {}).get('active'))
            detection = nav['navigation_status']['detection']
            self.assertIn(nav['navigation_status']['direction'], ('forward', 'rotate_left', 'rotate_right'))
            self.assertEqual(detection['sensor'], 'LIDAR2D')
            self.assertEqual(set(detection['obstacles']), {'left', 'center', 'right'})

            await asyncio.sleep(2)
            self.assertGreater(self.world.distance_travelled, 0.05)
            self.assertEqual(self.world.collisions, 0)

            await c.send(type='set_autonomous', enabled=False)      # parada de emergência
            await c.wait_for('autonomous_status', lambda m: not m['enabled'])
            await c.wait_for('sensor_data', lambda m: m.get('navigation_status', {}).get('active') is False)
            self.assertEqual(self.world.wheels, (0, 0, 0))

    async def test_serial_disconnect_and_reconnect(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.send(type='disconnect_serial')
            status = await c.wait_for('serial_status', lambda m: not m['connected'])
            self.assertIsNone(status['port'])
            await c.send(type='connect_serial', port='/dev/ttyNAOEXISTE')
            self.assertFalse((await c.wait_for('serial_status', lambda m: 'connected' in m))['connected'])
            await c.send(type='connect_serial', port='/dev/SIM')
            self.assertTrue((await c.wait_for('serial_status', lambda m: m['connected']))['connected'])

    async def test_bad_messages_do_not_kill_server(self):
        async with self.connect() as ws:
            await ws.send('isto não é json')
            await ws.send(json.dumps({'type': 'comando_desconhecido'}))
            await Client(ws).wait_for('sensor_data')

    async def test_tablet_and_last_client_disconnect_stops_robot(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.send(type='robot_face_heartbeat')
            await c.wait_for('sensor_data', lambda m: m['tablet_connected'])
            await c.send(type='move', m1=100, m2=100, m3=100)
            await c.wait_for('sensor_data', lambda m: m['robot_moving'])
        await asyncio.sleep(0.3)
        self.assertEqual(self.world.wheels, (0, 0, 0))

    async def test_hold_move_stops_when_not_renewed(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            # celular segurando: renova por ~0.5 s e some (dedo solto / Wi-Fi caiu)
            for _ in range(5):
                await c.send(type='move', m1=100, m2=0, m3=-100, hold=True)
                await asyncio.sleep(0.1)
            self.assertNotEqual(self.world.wheels, (0, 0, 0))
            await asyncio.sleep(rac.HOLD_TIMEOUT_S + 0.5)
            self.assertEqual(self.world.wheels, (0, 0, 0))

    async def test_move_without_hold_keeps_going(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            await c.send(type='move', m1=100, m2=0, m3=-100)   # botão do painel: sem trava
            await asyncio.sleep(rac.HOLD_TIMEOUT_S + 0.5)
            self.assertNotEqual(self.world.wheels, (0, 0, 0))
            await c.send(type='move', m1=0, m2=0, m3=0)

    async def test_lite_client_gets_no_images(self):
        async with self.connect() as full, self.connect() as lite:
            await Client(lite).send(type='set_lite', enabled=True)
            data_full = await Client(full).wait_for('sensor_data', lambda m: 'camera_image' in m and 'lidar_scan' in m)
            self.assertIn('camera_image', data_full)
            data_lite = await Client(lite).wait_for('sensor_data', lambda m: 'robot_moving' in m and 'lidar_scan' not in m)
            for key in rac.LITE_DROPPED_KEYS:
                self.assertNotIn(key, data_lite)
            self.assertIn('sensors_status', data_lite)

    async def test_voice_first_recognizer_wins(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            await c.send(type='voice_command', command='frente', text='José frente', source='jose')
            first = await c.wait_for('voice_command')
            self.assertEqual((first['status'], first['running']), ('ok', True))
            await c.wait_for('sensor_data', lambda m: m['robot_moving'])
            # o Chrome ouviu a mesma frase um instante depois: ignorado, e o movimento em curso NÃO é cancelado
            await c.send(type='voice_command', command='frente', text='josé frente', source='browser')
            second = await c.wait_for('voice_command', lambda m: m['source'] == 'browser')
            self.assertEqual((second['status'], second['running']), ('duplicate', False))
            await asyncio.sleep(0.3)
            self.assertNotEqual(self.world.wheels, (0, 0, 0))
            done = await c.wait_for('voice_command_done')
            self.assertEqual(done['command'], 'frente')

    async def test_voice_stop_is_never_a_duplicate_and_reopens_the_window(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.send(type='voice_command', command='frente', text='josé frente', source='jose')
            await c.wait_for('voice_command')
            await c.send(type='voice_command', command='parar', text='pare', source='browser')
            stop = await c.wait_for('voice_command', lambda m: m['command'] == 'parar')
            self.assertEqual(stop['status'], 'ok')
            await asyncio.sleep(0.2)
            self.assertEqual(self.world.wheels, (0, 0, 0))
            await c.send(type='voice_command', command='esquerda', text='josé esquerda', source='jose')
            nxt = await c.wait_for('voice_command', lambda m: m['command'] == 'esquerda')
            self.assertEqual(nxt['status'], 'ok')  # logo após parar, comando novo vale

    async def test_voice_gira_spins_in_place(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            _, _, theta0 = self.world.pose()
            await c.send(type='voice_command', command='gira', text='josé gira', source='jose')
            ack = await c.wait_for('voice_command')
            self.assertEqual((ack['status'], ack['running']), ('ok', True))
            await asyncio.sleep(1.0)
            x, y, theta = self.world.pose()
            self.assertNotAlmostEqual(math.remainder(theta - theta0, 2 * math.pi), 0.0, places=1)
            await c.send(type='voice_command', command='parar', text='pare')

    # ---- Freio suave (ABS): em 1 s a velocidade cai à metade e então o robô para ----

    def speed_now(self):
        return max(abs(w) for w in self.world.wheels)

    async def sample_speed(self, seconds, step=0.1):
        amostras = []
        for _ in range(int(seconds / step)):
            amostras.append(self.speed_now())
            await asyncio.sleep(step)
        return amostras

    async def test_voice_move_brakes_to_half_then_stops(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            await c.send(type='voice_command', command='frente', text='josé frente', source='jose')
            amostras = await self.sample_speed(rac.VOICE_MOVES['frente'][1] + 0.4)
            full = max(abs(v) for v in kinematics.direction_vector('forward', rac.VOICE_SPEED))
            self.assertEqual(max(amostras), full)  # começa na velocidade cheia
            freando = [a for a in amostras if 0 < a < full]
            self.assertTrue(freando, "tem que haver uma descida gradual, não um corte")
            self.assertGreaterEqual(min(freando), kinematics.MIN_RUN_PWM - 2)  # nunca abaixo do que o motor gira
            descida = [a for a in amostras[amostras.index(full):] if a > 0]
            self.assertEqual(descida, sorted(descida, reverse=True))  # só diminui
            self.assertEqual(amostras[-1], 0)  # e então para

    async def test_manual_release_brakes_but_emergency_stop_is_immediate(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            for _ in range(3):
                await c.send(type='move', m1=100, m2=0, m3=-100, hold=True)
                await asyncio.sleep(0.1)
            await c.send(type='move', m1=0, m2=0, m3=0, soft=True)  # soltou o botão (celular)
            await asyncio.sleep(0.45)
            meio = self.speed_now()
            self.assertTrue(kinematics.MIN_RUN_PWM - 2 <= meio < 100, f"freando, mas era {meio}")
            await asyncio.sleep(1.0)
            self.assertEqual(self.speed_now(), 0)  # parou depois de 1 s

            # parada de emergência (sem soft) corta na hora, até no meio de uma freada
            for _ in range(3):
                await c.send(type='move', m1=100, m2=0, m3=-100, hold=True)
                await asyncio.sleep(0.1)
            await c.send(type='move', m1=0, m2=0, m3=0, soft=True)
            await asyncio.sleep(0.3)
            self.assertGreater(self.speed_now(), 0)
            await c.send(type='move', m1=0, m2=0, m3=0)  # PARAR
            await asyncio.sleep(0.15)
            self.assertEqual(self.world.wheels, (0, 0, 0))

    async def test_changing_direction_brakes_first(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            await c.send(type='move', m1=100, m2=0, m3=-100)  # frente, sem hold (botão do painel)
            await asyncio.sleep(0.3)
            self.assertEqual(self.world.wheels, (100, 0, -100))
            await c.send(type='move', m1=0, m2=-100, m3=100)  # esquerda
            await asyncio.sleep(0.15)
            m1, m2, m3 = self.world.wheels
            self.assertTrue(m2 == 0 and 50 <= m1 < 100, f"ainda freando a frente: {self.world.wheels}")
            await asyncio.sleep(0.6)  # a freada é curta (0,4 s em PWM 100): já virou
            self.assertEqual(self.world.wheels, (0, -100, 100))

    async def test_same_direction_new_speed_does_not_brake(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            await c.send(type='move', m1=60, m2=0, m3=-60)
            await asyncio.sleep(0.2)
            await c.send(type='move', m1=120, m2=0, m3=-120)  # só mudou a velocidade (slider)
            await asyncio.sleep(0.2)
            self.assertEqual(self.world.wheels, (120, 0, -120))
            await c.send(type='move', m1=0, m2=0, m3=0)

    async def test_lite_client_can_ask_for_the_main_camera_only(self):
        async with self.connect() as phone:
            await Client(phone).send(type='set_lite', enabled=True, camera=True)
            # as primeiras mensagens podem chegar antes de o servidor processar o pedido: espera uma já "leve"
            data = await Client(phone).wait_for('sensor_data', lambda m: 'camera_image' in m and 'lidar_scan' not in m)
            self.assertIn('camera_image', data)
            for key in ('lidar_scan', 'realsense_image'):
                self.assertNotIn(key, data)

    # ---- Teclado numérico (8 direções), calibração e limites ----

    async def test_drive_numpad_sends_the_kinematics_pwm_and_moves_the_right_way(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            for key, ideal in ((8, 0), (6, -90), (4, 90), (2, 180), (9, -45), (7, 45)):
                await c.send(type='drive', key=key, speed=60)
                await asyncio.sleep(0.15)
                self.assertEqual(self.world.wheels, kinematics.numpad_vector(key, 60), key)
                from simulator import wheels_to_body_velocity
                vx, vy, _ = wheels_to_body_velocity(*self.world.wheels)
                angle = math.degrees(math.atan2(vy, vx))
                self.assertLess(abs((angle - ideal + 180) % 360 - 180), 20, f"tecla {key}: {angle:.0f}°")
                await c.send(type='drive', key=5)  # o 5 para o robô
                await asyncio.sleep(0.15)
                self.assertEqual(self.world.wheels, (0, 0, 0))

    async def test_drive_ignores_invalid_keys_and_clamps_the_speed(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            await c.send(type='drive', key=0, speed=60)
            await c.send(type='drive', key='abc', speed=60)
            await asyncio.sleep(0.15)
            self.assertEqual(self.world.wheels, (0, 0, 0))
            await c.send(type='drive', key=8, speed=9999)  # velocidade absurda: vira o nível máximo (100)
            await asyncio.sleep(0.15)
            self.assertEqual(self.world.wheels, kinematics.numpad_vector(8, 100))
            self.assertLessEqual(max(abs(w) for w in self.world.wheels), kinematics.HARD_MAX_PWM)
            await c.send(type='drive', key=5)

    async def test_raw_motor_commands_never_pass_the_pwm_ceiling(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            await c.send(type='move', m1=255, m2=-255, m3=200)
            await asyncio.sleep(0.15)
            self.assertEqual(self.world.wheels, (kinematics.HARD_MAX_PWM, -kinematics.HARD_MAX_PWM, kinematics.HARD_MAX_PWM))
            await c.send(type='move', m1=0, m2=0, m3=0)

    async def test_repeated_identical_commands_do_not_flood_the_serial(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            sim = self.server.robot.serial_port
            antes = len(sim.received)
            for _ in range(12):  # o botão segurado repete a cada 0,15 s
                await c.send(type='drive', key=8, speed=60, hold=True)
                await asyncio.sleep(0.05)
            escritos = len(sim.received) - antes
            self.assertLessEqual(escritos, 3, f"{escritos} escritas para o mesmo comando")
            self.assertEqual(self.world.wheels, kinematics.numpad_vector(8, 60))
            await c.send(type='drive', key=5)

    async def test_simulator_calibration_never_touches_the_robot_file(self):
        # No --sim, mexer na calibração não grava o arquivo do robô de verdade, e o "padrão" é a cinemática pura
        self.assertFalse(self.server.persist_calibration)
        async with self.connect() as ws:
            c = Client(ws)
            cal = await c.wait_for('calibration')
            self.assertEqual(cal['teclas'], {})  # sem a frente/trás acertadas no robô real
            await c.send(type='set_calibration', ganhos=[1.3, 1.8, 1.0])
            await c.wait_for('calibration', lambda m: m['ganhos'] == [1.3, 1.8, 1.0])
            self.assertFalse(os.path.exists(kinematics.CALIBRATION_FILE))  # nada foi gravado
            await c.send(type='reset_calibration')
            volta = await c.wait_for('calibration', lambda m: m['ganhos'] == list(kinematics.DEFAULT_GAINS))
            self.assertEqual(volta['teclas'], {})

    async def test_mirroring_a_key_sets_the_inverse_on_the_opposite_key(self):
        self.server.persist_calibration = True
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('calibration')
            await c.send(type='set_key_pwm', key='4', pwm=[50, -80, 60], espelhar=True)
            cal = await c.wait_for('calibration', lambda m: '6' in m['teclas'])
            self.assertEqual(cal['teclas'], {'4': [50, -80, 60], '6': [-50, 80, -60]})
            await c.send(type='set_key_pwm', key='4', pwm=None, espelhar=True)  # voltar tira os dois
            vazio = await c.wait_for('calibration', lambda m: m['teclas'] == {})
            self.assertEqual(vazio['tabela']['6'], list(kinematics.numpad_vector(6, 60)))

    async def test_calibration_is_sent_on_connect_and_changes_live(self):
        self.server.persist_calibration = True  # o teste confere o arquivo
        async with self.connect() as ws:
            c = Client(ws)
            cal = await c.wait_for('calibration')
            self.assertEqual(cal['ganhos'], list(kinematics.DEFAULT_GAINS))
            self.assertEqual(cal['limites']['pwm_min_base'], 50)
            self.assertEqual(cal['limites']['pwm_max_base'], 100)
            await c.send(type='set_calibration', ganhos=[1.2, 1.9, 1.0], correcao_lateral=0.05)
            novo = await c.wait_for('calibration', lambda m: m['ganhos'] == [1.2, 1.9, 1.0])
            self.assertEqual(novo['correcao_lateral'], 0.05)
            # a nova calibração já vale no próximo movimento e fica gravada no arquivo
            await c.send(type='drive', key=6, speed=60)
            await asyncio.sleep(0.15)
            self.assertEqual(self.world.wheels, kinematics.numpad_vector(6, 60, kinematics.Calibration(
                ganhos=[1.2, 1.9, 1.0], correcao_lateral=0.05)))
            self.assertEqual(kinematics.Calibration.load().ganhos, [1.2, 1.9, 1.0])
            await c.send(type='drive', key=5)
            await c.send(type='reset_calibration')
            volta = await c.wait_for('calibration', lambda m: m['ganhos'] == list(kinematics.DEFAULT_GAINS))
            self.assertEqual(volta['correcao_lateral'], 0.0)

    async def test_per_key_pwm_can_be_tuned_live_and_is_used_by_the_key(self):
        self.server.persist_calibration = True  # o teste confere o arquivo
        async with self.connect() as ws:
            c = Client(ws)
            cal = await c.wait_for('calibration')
            self.assertEqual(cal['tabela']['4'], list(kinematics.numpad_vector(4, 60)))  # a tela mostra o valor atual
            await c.send(type='set_key_pwm', key='4', pwm=[50, -80, 50])
            novo = await c.wait_for('calibration', lambda m: m['teclas'] == {'4': [50, -80, 50]})
            self.assertEqual(novo['tabela']['4'], [50, -80, 50])
            await c.send(type='drive', key=4, speed=60)
            await asyncio.sleep(0.15)
            self.assertEqual(self.world.wheels, (50, -80, 50))
            await c.send(type='drive', key=5)
            self.assertEqual(kinematics.Calibration.load().teclas, {'4': [50, -80, 50]})  # ficou gravado
            await c.send(type='set_key_pwm', key='4', pwm=None)  # volta à conta
            volta = await c.wait_for('calibration', lambda m: m['teclas'] == {})
            self.assertEqual(volta['tabela']['4'], list(kinematics.numpad_vector(4, 60)))

    async def test_invalid_per_key_pwm_is_refused(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('calibration')
            for key, pwm in (('4', [20, -80, 50]), ('4', [50, -150, 50]), ('5', [50, 50, 50]), ('x', [50, 50, 50])):
                await c.send(type='set_key_pwm', key=key, pwm=pwm)
                await c.wait_for('calibration_error')
                atual = await c.wait_for('calibration')
                self.assertEqual(atual['teclas'], {})  # nada foi gravado

    async def test_invalid_calibration_is_refused_and_the_screen_gets_the_valid_one_back(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('calibration')
            await c.send(type='set_calibration', ganhos=[1.0, 3.0, 1.0])  # mais de 2:1 entre motores
            erro = await c.wait_for('calibration_error')
            self.assertIn('2', erro['error'])
            atual = await c.wait_for('calibration')
            self.assertEqual(atual['ganhos'], list(kinematics.DEFAULT_GAINS))
            self.assertEqual(self.server.robot.calibration.ganhos, list(kinematics.DEFAULT_GAINS))

    async def test_direction_change_brake_is_proportional_to_the_speed(self):
        async def tempo_para_virar(level):
            async with self.connect() as ws:
                c = Client(ws)
                await c.wait_for('sensor_data')
                await c.send(type='drive', key=8, speed=level)
                await asyncio.sleep(0.2)
                alvo = kinematics.numpad_vector(4, level)
                t0 = time.monotonic()
                await c.send(type='drive', key=4, speed=level)  # troca de direção: freia e vira
                while self.world.wheels != alvo and time.monotonic() - t0 < 2:
                    await asyncio.sleep(0.01)
                dt = time.monotonic() - t0
                await c.send(type='drive', key=5)
                await asyncio.sleep(0.1)
                return dt
        lento, rapido = await tempo_para_virar(60), await tempo_para_virar(100)
        self.assertLess(lento, 0.6)  # bem menos que o 1 s antigo
        self.assertGreater(rapido, lento * 1.2)  # mais rápido de PWM = freada mais longa, na proporção
        ref = rac.DIRECTION_BRAKE_S * max(abs(v) for v in kinematics.numpad_vector(8, 60)) / rac.DIRECTION_BRAKE_REF_PWM
        self.assertAlmostEqual(lento, ref, delta=0.15)

    async def test_voice_command_moves_then_stops(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.wait_for('sensor_data')
            x0, y0, _ = self.world.pose()
            await c.send(type='voice_command', command='frente', text='vai pra frente', source='jose')
            ack = await c.wait_for('voice_command')
            self.assertEqual((ack['command'], ack['status'], ack['source']), ('frente', 'ok', 'jose'))
            self.assertTrue(ack['running'])
            await c.wait_for('sensor_data', lambda m: m['robot_moving'])
            done = await c.wait_for('voice_command_done')
            self.assertEqual(done['command'], 'frente')
            self.assertEqual(self.world.wheels, (0, 0, 0))
            x1, y1, _ = self.world.pose()
            self.assertGreater(math.hypot(x1 - x0, y1 - y0), 0.1)

    async def test_voice_stop_interrupts_move(self):
        async with self.connect() as ws:
            c = Client(ws)
            await c.send(type='voice_command', command='volta_completa', text='volta completa')
            await c.wait_for('sensor_data', lambda m: m['robot_moving'])
            await c.send(type='voice_command', command='parar', text='para')
            ack = await c.wait_for('voice_command', lambda m: m['command'] == 'parar')
            self.assertFalse(ack['running'])
            await asyncio.sleep(0.2)
            self.assertEqual(self.world.wheels, (0, 0, 0))
            await c.send(type='voice_command', command='me_segue', text='me segue')
            ack = await c.wait_for('voice_command', lambda m: m['command'] == 'me_segue')
            self.assertEqual(ack['status'], 'no_follower')  # sem o verpessoa rodando não tem quem reconheça a pessoa
            self.assertEqual(self.world.wheels, (0, 0, 0))


if __name__ == '__main__':
    unittest.main()
