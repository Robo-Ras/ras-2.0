# RAS 2.0 — Documentação Completa

Este documento explica como o RAS 2.0 funciona: o que mudou em relação à versão anterior, como rodar,
como cada parte do sistema se comunica e como testar tudo sem o robô.

Para começar rápido, veja o [README](README.md). Aqui está o "por dentro".

---

## Sumário

1. [O que mudou da versão anterior](#1-o-que-mudou-da-versão-anterior)
2. [Visão geral da arquitetura](#2-visão-geral-da-arquitetura)
3. [Como rodar](#3-como-rodar)
4. [Estrutura de pastas](#4-estrutura-de-pastas)
5. [Backend em detalhe](#5-backend-em-detalhe)
6. [Sensores](#6-sensores)
7. [Navegação autônoma](#7-navegação-autônoma)
8. [Simulador](#8-simulador)
9. [Frontend](#9-frontend)
10. [Protocolo WebSocket (mensagens)](#10-protocolo-websocket-mensagens)
11. [Arduino e cinemática](#11-arduino-e-cinemática)
12. [Testes](#12-testes)
13. [Colocando no robô real (checklist)](#13-colocando-no-robô-real-checklist)
14. [Solução de problemas](#14-solução-de-problemas)
15. [Próximos passos sugeridos](#15-próximos-passos-sugeridos)
16. [Seguir uma pessoa ("José, me siga")](#16-seguir-uma-pessoa-josé-me-siga)

---

## 1. O que mudou da versão anterior

### Antes (RAS 1.x)

- O backend rodava no notebook: `source ~/L515/bin/activate`, `cd librealsense/build/wrappers/python`, `python3 robto_autonomous_control.py`.
- O frontend era acessado pelo preview do **Lovable** (na nuvem).
- O repositório no GitHub tinha só parte do frontend (`src/components` e `src/pages`); o projeto completo estava apenas numa pasta local.
- Sensores: Intel RealSense **L515** e **D435**.
- Não havia como testar sem o robô.

### Agora (RAS 2.0)

| Tema | Mudança |
|------|---------|
| Execução | Um único comando (`./start.sh`) sobe backend + frontend no próprio notebook |
| Lovable | Não é mais necessário; o frontend completo está em `frontend/` |
| Sensores | **Logitech C270** (câmera RGB frontal) + **RealSense D435** (cor + profundidade) + **LiDAR 2D** (LD06/LD19 ou RPLIDAR). A L515 saiu do robô |
| Sem robô | Modo `--sim`: robô, Arduino, câmera e LiDAR simulados |
| Testes | `./test.sh` com 29 testes automáticos do backend + checagem/build do frontend |
| Pasta da librealsense | Não é mais preciso rodar de dentro dela; o backend carrega a biblioteca sozinho |

### Bugs corrigidos

| Problema | O que acontecia | Correção |
|----------|-----------------|----------|
| Status da navegação | Backend mandava `navigation`, frontend lia `navigation_status` → o painel nunca mostrava nada | Backend manda os dois, no formato que o `AutonomousControl` espera |
| Botão "Desconectar" | Frontend mandava `disconnect_serial`, backend não tratava | Implementado (também para os motores) |
| Desligar o modo autônomo | O robô continuava com o último comando (o Arduino mantém o último valor) | Ao desligar, o backend manda parar |
| Obstáculo bem à frente | O navegador só comparava esquerda × direita; um obstáculo no centro podia passar despercebido | Agora olha o **corredor à frente** do robô |
| Oscilação perto de paredes | O robô ficava alternando "gira esquerda / gira direita" sem sair do lugar | Mantém o mesmo sentido de giro até o caminho abrir |
| Câmeras no modo básico | `RealSenseController.start()` nunca era chamado; as câmeras só ligavam com o YOLO | Sensores iniciam junto com o backend |
| `DirectionalControl.tsx` no GitHub | Arquivo vazio (1 byte) | Restaurado da cópia local |
| Lista de portas | Só aparecia após clicar em "atualizar" | Backend envia a lista assim que o navegador conecta |
| Mensagem inválida | Um JSON inválido derrubava a conexão | Ignorada com aviso no terminal |
| Interface fechada | Se o navegador fechasse, o robô continuava andando | Quando o último cliente desconecta, o robô para |
| Formato dos objetos | Tracker básico mandava `bbox` como tupla e o frontend esperava `{x,y,w,h}` | Unificado no formato do YOLO |

---

## 2. Visão geral da arquitetura

```mermaid
flowchart LR
    subgraph Notebook
        subgraph Frontend["Frontend (React + Vite) :8080"]
            UI["Painel / (Index.tsx)"]
            TAB["Tablet /tablet"]
        end
        subgraph Backend["Backend Python :8765"]
            WS["WebSocketServer"]
            PER["perceive()<br/>thread de visão"]
            NAV["AutonomousNavigator"]
            DET["ObstacleDetector"]
            RC["RobotController"]
            SM["SensorManager"]
            YOLO["MultiCameraTracker (YOLO)"]
            FOL["FollowController<br/>(person_follow.py)"]
        end
        VP["verpessoa<br/>person_following.ras.bridge<br/>YOLO + ByteTrack + OSNet ReID"]
    end

    UI <-- "WebSocket JSON" --> WS
    TAB <-- "WebSocket JSON" --> WS
    WS --> PER --> SM
    PER --> DET
    PER --> YOLO
    WS --> NAV --> RC
    WS <-- "follow_frame / follow_observation" --> VP
    WS --> FOL --> RC
    SM --> C270["Câmera C270"]
    SM --> LIDAR["LiDAR 2D<br/>LD06 / RPLIDAR"]
    SM --> D435["RealSense D435<br/>cor + profundidade"]
    RC -- "Serial 9600<br/>m1,m2,m3" --> ARD["Arduino + 3 motores"]
```

O ciclo principal roda **10 vezes por segundo**:

1. A thread de percepção lê a C270, a D435 e a última volta do LiDAR.
2. Calcula os obstáculos (setores esquerda/centro/direita e o corredor à frente).
3. Se o YOLO estiver ligado, detecta objetos e mede a distância deles.
4. Se o modo autônomo estiver ligado, o navegador decide o movimento e o `RobotController` manda para o Arduino.
5. Se o "me siga" estiver ligado, o `FollowController` decide pela última observação do verpessoa (seção 16).
6. Tudo é enviado ao navegador numa mensagem `sensor_data`.

Os comandos manuais (botões, WASD) vão do navegador para o backend e direto para o Arduino, sem esperar o ciclo. Comandos de voz (navegador ou José) viram um movimento curto com parada automática.

No **modo `--sim`**, as caixas da direita (câmera, LiDAR, Arduino) são substituídas por versões simuladas
que leem e alteram um mundo virtual. O resto do código é **exatamente o mesmo** do robô real.

---

## 3. Como rodar

### Comandos principais

```bash
cd ~/ras-2.0

./start.sh            # robô real (detecta C270, D435 e LiDAR sozinho)
./start.sh --sim      # sem o robô: tudo simulado
./test.sh             # roda os testes internos
./start.sh --help     # todas as opções
```

O navegador abre em **http://localhost:8080**. `Ctrl+C` no terminal encerra backend e frontend; antes de sair
o backend manda `0,0,0` para os motores.

Na primeira execução, o `start.sh` roda `npm ci` para instalar as dependências do frontend.

### Opções do `start.sh`

As opções `--lan`, `--no-browser` e `--help` são do próprio script; **todas as outras** são repassadas ao backend.

| Opção | Padrão | Descrição |
|-------|--------|-----------|
| `--sim` | — | Simula robô, Arduino, câmera e LiDAR. A porta `SIM` já vem conectada |
| `--no-auto-connect` | — | No `--sim`, não conecta o Arduino simulado sozinho (para testar o fluxo de conexão) |
| `--lan` | — | Libera acesso por outros aparelhos na rede (tablet) |
| `--no-browser` | — | Não abre o navegador |
| `--voz` | — | Também sobe o assistente de voz José; o rosto abre em **http://localhost:8090** (veja `voz/README.md`) |
| `--controle` | — | Também sobe o controle para o celular em **http://\<ip-do-notebook\>:8100** (abre o backend para a rede) |
| `--host` | `127.0.0.1` | Endereço do WebSocket (o `--lan` usa `0.0.0.0`) |
| `--port` | `8765` | Porta do WebSocket |
| `--camera` | `auto` | `auto`, `usb` ou `none` |
| `--camera-device` | procura a C270 | Ex.: `/dev/video2` ou `2` |
| `--camera-fov` | `60` | Campo de visão horizontal da câmera, em graus (C270 ≈ 60°) |
| `--realsense` | `auto` | D435: `auto` (usa se estiver conectada), `on`, `off` |
| `--lidar` | `auto` | `auto`, `ld06`, `rplidar`, `rplidar-c1`, `none` |
| `--lidar-port` | detecta | Ex.: `/dev/ttyUSB1` |
| `--lidar-baud` | do modelo | Força outra velocidade serial |
| `--lidar-offset` | `0` | Graus para alinhar o 0° do LiDAR com a frente do robô |
| `--lidar-flip` | — | LiDAR montado de cabeça para baixo |

### Variáveis de ambiente

| Variável | Padrão | Para quê |
|----------|--------|----------|
| `RAS_VENV` | `~/L515` | Venv do Python usado pelo `start.sh` e `test.sh` |
| `RAS_REALSENSE_DIR` | `~/librealsense/build/wrappers/python` | Build local do `pyrealsense2` (se não existir, usa a do pip) |
| `VITE_WS_URL` | mesmo host da página, porta 8765 | Força outro endereço do backend no frontend |

### Acessando pelo tablet

```bash
./start.sh --lan
```

No tablet (mesma rede Wi-Fi), abra `http://<ip-do-notebook>:8080/tablet`. Para descobrir o IP: `hostname -I`.

> Sem `--lan`, o backend só aceita conexões do próprio notebook. Isso é proposital: com `--lan`,
> qualquer pessoa na mesma rede consegue controlar o robô.

### Rodando as partes separadamente (opcional)

```bash
# Terminal 1 - backend
source ~/L515/bin/activate
cd ~/ras-2.0/backend
python3 robot_autonomous_control.py --sim

# Terminal 2 - frontend
cd ~/ras-2.0/frontend
npm run dev
```

---

## 4. Estrutura de pastas

```
ras-2.0/
├── start.sh                    # sobe backend + frontend
├── test.sh                     # testes internos
├── README.md                   # guia rápido
├── COMO_RODAR.md               # passo a passo para ligar o robô
├── DOCUMENTACAO.md             # este arquivo
├── arduino/
│   └── arduino_robot_control.ino
├── comandos_voz.json           # dicionário dos comandos de voz (palavras e variações), do José e do Chrome
├── voz/                        # assistente de voz José (veja voz/README.md)
│   ├── jose.py                       # escuta, transcreve (faster-whisper), manda comandos ao backend e serve o rosto (8090)
│   ├── web/index.html                # página do rosto
│   ├── rostojose/                    # rostos do José
│   ├── historinhas/                  # histórias .mp3 (fora do git)
│   └── requirements.txt
├── backend/
│   ├── robot_autonomous_control.py   # servidor, obstáculos, navegação, Arduino
│   ├── kinematics.py                 # cinemática das 3 rodas omni, 8 direções, limites de PWM, calibração
│   ├── calibracao_robo.json          # força dos motores e correções (editável pelo cartão Calibração)
│   ├── sensors.py                    # C270, D435, LD06, RPLIDAR
│   ├── simulator.py                  # mundo simulado e sensores falsos
│   ├── robot_tracking_system.py      # YOLO + Kalman
│   ├── person_follow.py              # "José, me siga": controlador e conversa com o verpessoa (seção 16)
│   ├── requirements.txt
│   ├── yolov8n.pt                    # modelo YOLO (fora do git; baixado sozinho se faltar)
│   └── tests/
│       ├── test_lidar_protocols.py
│       ├── test_navigation.py
│       ├── test_server.py
│       ├── test_person_follow.py
│       └── test_yolo.py
└── frontend/
    ├── package.json, vite.config.ts, tailwind.config.ts, ...
    └── src/
        ├── pages/Index.tsx           # painel principal
        ├── pages/TabletStatus.tsx    # carinha do tablet
        ├── pages/VerPessoa.tsx       # tela "Ver pessoa" (/pessoa): quem o verpessoa vê e quem está travado
        ├── lib/personFollow.ts       # tipos e estado do "ver pessoa" / "me siga"
        ├── lib/ws.ts                 # endereço do backend
        ├── lib/drive.ts              # teclado numérico (7 8 9 / 4 5 6 / 1 2 3), velocidade 60-100; só manda a tecla
        ├── lib/voiceCommands.ts      # vocabulário de voz (o mesmo do José)
        └── components/
            ├── StatusBar.tsx         # barra fixa: status dos sensores + PARAR
            ├── Lidar2DView.tsx       # mapa de pontos do LiDAR 2D (com tela de espera)
            ├── (pages/Controle.tsx)  # controle do celular (/controle, porta 8100)
            ├── CameraPanel.tsx       # C270 e D435 + caixas do YOLO
            ├── PersonView.tsx        # quadro analisado pelo verpessoa + caixas (amarelo = pessoas, verde = alvo)
            ├── PersonFollowCard.tsx  # card "Ver pessoa" do painel
            ├── PersonFollowControls.tsx  # botões Me siga / Só travar / Parar de seguir
            ├── ObstaclePanel.tsx     # distâncias por setor (chão e altura)
            ├── AutonomousControl.tsx
            ├── DirectionalControl.tsx
            ├── MotorSpeedControl.tsx
            ├── SerialConnectionControl.tsx
            ├── VoiceControl.tsx
            └── ui/                   # componentes shadcn
```

---

## 5. Backend em detalhe

Arquivo principal: `backend/robot_autonomous_control.py`.

### Classes

| Classe / função | Responsabilidade |
|-----------------|------------------|
| `SensorManager` | Guarda a C270, a D435 e o LiDAR; inicia, lê e para todos. Se um sensor falha ao iniciar, é descartado e o sistema segue sem ele |
| `ObstacleDetector` | `analyze_scan()` para o LiDAR 2D e `analyze_height()` para a profundidade da D435 |
| `merge_obstacles()` | Junta os obstáculos de vários sensores, ficando com a menor distância de cada setor |
| `ObjectTracker` | Tracker "básico" por profundidade (só com a D435), código original |
| `AutonomousNavigator` | Máquina de estados da navegação (seção 7) |
| `RobotController` | Conexão serial com o Arduino (ou o Arduino simulado), comandos de movimento |
| `FollowSession` / `FollowController` | `person_follow.py`: conexão com o verpessoa, quadros enviados, última observação e a decisão do "me siga" (seção 16) |
| `WebSocketServer` | Recebe comandos do navegador, roda o ciclo de sensores e envia `sensor_data` |
| `build_system()` | Monta tudo a partir das opções de linha de comando |

### Threads e desempenho

- O WebSocket roda num loop `asyncio`.
- A leitura de câmeras + YOLO roda numa **thread separada** (`ThreadPoolExecutor` de 1 thread), para que comandos
  manuais continuem respondendo mesmo quando o YOLO está processando.
- O LiDAR lê a serial numa thread própria e guarda só a última volta completa.
- O modelo YOLO só é carregado na primeira vez que o switch "YOLO Tracking" é ligado (demora alguns segundos).

### Segurança

- Ao desligar o modo autônomo → `stop`.
- Ao desconectar o Arduino → `0,0,0` antes de fechar a porta.
- Quando **todos** os navegadores fecham → modo autônomo desligado e `stop` (o processo do verpessoa não conta como navegador).
- "Me siga": observação velha, pessoa não confirmada, obstáculo no corredor ou o verpessoa caindo → `stop` (seção 16).
- Ao encerrar o backend (`Ctrl+C` ou `SIGTERM`) → `stop`.
- Valores de motor sempre limitados a `-255..255` antes de enviar.
- A porta do LiDAR é removida da lista de portas do Arduino, para não ser escolhida por engano.

> Observação: no controle manual, o frontend manda **um** comando ao pressionar a tecla; o Arduino mantém esse
> comando até receber outro (como já era antes). O "robot_moving" do tablet volta para "Parado" 0,3 s após o
> último comando, mesmo que as rodas ainda estejam girando. Esse comportamento é da versão anterior e foi mantido.

---

## 6. Sensores

Arquivo: `backend/sensors.py`.

### Convenção de ângulos

Todos os dados do LiDAR são convertidos para o **referencial do robô**:

```
            0° (frente)
               ▲
   +90°  ◄─── robô ───►  -90°
 (esquerda)          (direita)
               ▼
            ±180° (trás)
```

Os LiDARs medem no sentido **horário**; a conversão inverte o sentido, aplica `--lidar-offset` e, se pedido,
`--lidar-flip`. As distâncias vão em metros; `0` significa "sem leitura".

### Câmera C270 (`UsbCamera`)

- Usa OpenCV com V4L2, 640×480, MJPG, buffer de 1 frame (menos atraso).
- Detecção automática: procura em `/sys/class/video4linux` pelo ID USB da C270 (`046d:0825`) ou pelo nome "C270".
  Se não achar, usa a primeira webcam disponível (por exemplo, a do notebook).
- Câmeras RealSense que aparecem como webcam são ignoradas (a D435 é tratada pela `RealSenseCamera`).
- Não tem profundidade: a distância dos objetos vem do LiDAR (seção 6.5).

### RealSense D435 (`RealSenseCamera`)

- Detectada sozinha: o backend usa a primeira RealSense conectada (`--realsense off` ignora).
- `load_pyrealsense2()` carrega a build local `~/librealsense/build/wrappers/python` se existir (era necessária para a L515,
  que já saiu do robô); senão, usa o `pyrealsense2` do pip. A D435 funciona com as duas.
- Tenta os perfis 640×480 / 320×240 de profundidade, alinhada à imagem colorida, e converte a profundidade para metros.
- Ligue numa porta **USB 3** (azul): em USB 2 ela pode não abrir cor + profundidade juntas.
- A C270 é a câmera principal; a D435 aparece logo abaixo dela no card **Câmeras**. Se só a D435 estiver conectada, ela vira a principal.

### LiDAR 2D

Dois drivers, escritos direto em `pyserial` (sem dependências novas):

| Modelo | Classe | Serial | Funcionamento |
|--------|--------|--------|---------------|
| LDROBOT **LD06 / LD19** | `LD06Lidar` | 230400 baud | O sensor transmite sozinho. Pacotes de 47 bytes (cabeçalho `0x54 0x2C`, 12 pontos, CRC-8) |
| Slamtec **RPLIDAR A1/A2** | `RPLidar` | 115200 baud | Comando `SCAN` (`A5 20`), amostras de 5 bytes. O motor do A1 liga com DTR baixo |
| Slamtec **RPLIDAR C1** | `RPLidar` | 460800 baud | Mesmo protocolo (`--lidar rplidar-c1`) |

**Detecção automática** (`--lidar auto`): percorre as portas seriais (ignora `ttyACM*`, típicas de Arduino, e `ttyS*`):

1. Abre a 230400 e só **escuta**: se aparecer um pacote LD06 válido (com CRC correto) → LD06.
2. Senão, manda `GET_HEALTH` a 115200 e depois a 460800: se responder `A5 5A` → RPLIDAR.

Se a detecção atrapalhar (por exemplo, abrir a porta do Arduino), passe o modelo e a porta explicitamente:
`./start.sh --lidar ld06 --lidar-port /dev/ttyUSB1`.

### YOLO com C270 + LiDAR

Arquivo: `backend/robot_tracking_system.py`.

- Modelo `yolov8n.pt`, detecção a cada 3 frames, filtro de Kalman suavizando a posição de cada objeto entre detecções.
- **Distância de cada objeto:**
  - com a D435: mediana da profundidade numa janela no centro da caixa;
  - com C270: calcula o **ângulo** do centro da caixa na imagem (usando o campo de visão de 60°) e pega a menor
    leitura do LiDAR em ±3° desse ângulo.
- Os objetos viram obstáculos por setor (`_convert_tracking_to_obstacles`) e entram na navegação junto com o LiDAR.

> Para a fusão funcionar bem, a câmera e o LiDAR devem estar alinhados (ambos apontando para a frente do robô)
> e o 0° do LiDAR deve coincidir com a frente (ajuste com `--lidar-offset`).

---

## 7. Navegação autônoma

### Leitura de obstáculos do LiDAR

`ObstacleDetector.analyze_scan()` produz:

- **Setores** (para a interface e para escolher o lado do giro):

  | Setor | Ângulos |
  |-------|---------|
  | esquerda | 20° a 70° |
  | centro | -20° a 20° |
  | direita | -70° a -20° |

  Cada setor tem a menor distância e a flag "bloqueado" (< 0,5 m).

- **`path_distance`** (o que decide se dá para andar): distância até o primeiro ponto dentro do **corredor**
  à frente do robô, com meia largura de 0,3 m (raio do robô ≈ 0,2 m + margem).

```
        corredor (0,6 m)
        |<-------->|
        |    •     |   ← este ponto bloqueia (está no corredor)
   •    |          |   ← este não bloqueia (está fora)
        |          |
        |  [robô]  |
```

Por que o corredor? Com setores largos, uma parede **ao lado** do robô (que não atrapalha andar para frente)
aparecia nos setores esquerda/direita e fazia o robô travar girando. O corredor só considera o que realmente
está no caminho.

Para sensores sem corredor (D435, YOLO), o setor central faz esse papel.

### Máquina de estados (`AutonomousNavigator`)

```mermaid
stateDiagram-v2
    [*] --> moving_forward
    moving_forward --> avoiding: caminho bloqueado (< 0,8 m)
    moving_forward --> scanning: 15 passos andando
    avoiding --> avoiding: ainda bloqueado (mesmo sentido)
    avoiding --> moving_forward: caminho livre
    scanning --> moving_forward: 6 passos girando
```

| Estado | Comando | Velocidade |
|--------|---------|------------|
| `moving_forward` | `forward` | velocidade base (slider "Velocidade Autônoma") |
| `avoiding` | `rotate_left` ou `rotate_right` — para o lado **com mais espaço** | 60% da base |
| `scanning` | `rotate_right` (gira para observar o ambiente) | 50% da base |

Cada passo dura 100 ms. Regras importantes:

- O obstáculo tem prioridade sobre o escaneamento.
- Ao sair do desvio ou do escaneamento, o caminho é checado de novo antes de andar.
- Enquanto continuar bloqueado, o robô gira **sempre para o mesmo lado** (não oscila).

### Parâmetros ajustáveis

| Onde | Parâmetro | Padrão |
|------|-----------|--------|
| `AutonomousNavigator` | `safe_distance` | 0,8 m |
| `AutonomousNavigator` | `forward_steps` / `scan_steps` / `rotation_steps_45deg` | 15 / 6 / 2 |
| `ObstacleDetector` | `safe_distance` (flag dos setores) | 0,5 m |
| `ObstacleDetector` | `corridor_half_width` | 0,3 m |
| `ObstacleDetector.SCAN_SECTORS` | ângulos dos setores | ver tabela acima |

Se mudar os setores, mude também `SECTORS` em `frontend/src/components/Lidar2DView.tsx` (é só desenho).

---

## 8. Simulador

Arquivo: `backend/simulator.py`. Ativado com `--sim`.

### O mundo

- Sala de **6 × 5 m** com paredes de 1,2 m.
- 3 caixas (laranja, verde, roxa) e 2 cilindros (uma "pessoa"/coluna azul e uma lixeira vermelha).
- O robô é um círculo de 0,2 m de raio. Começa em (0,7; 0,7) virado 30°.
- Física a 50 Hz em tempo real. Se o movimento causaria colisão, o robô não anda e o contador `collisions` aumenta.

### Movimento

Os comandos das rodas são decompostos nos três movimentos que os botões da interface definem
(frente, lateral, giro). Assim, o simulador faz **exatamente** o que cada botão diz fazer:

| Constante | Valor |
|-----------|-------|
| Velocidade linear com PWM 255 | 0,5 m/s |
| Velocidade angular com PWM 255 | 3 rad/s |

### Componentes simulados

| Classe | Imita | Detalhes |
|--------|-------|----------|
| `SimArduino` | `serial.Serial` com o `.ino` | Aceita `m1,m2,m3\n` com as mesmas regras do `parseCommand()` (limite ±255, `toInt()` do Arduino, ignora linhas inválidas) e responde as mesmas mensagens |
| `SimLidar` | LiDAR 2D | 360 pontos por volta, 10 Hz, ruído de 1 cm, sentido horário como o sensor real |
| `SimCamera` | C270 | 640×480, 60°, 15 fps, sem profundidade. Imagem 3D por raycasting + mini-mapa |

### Mini-mapa da câmera simulada

No canto superior direito da imagem:

- retângulos/círculos coloridos = obstáculos;
- pontos amarelos = leituras do LiDAR;
- linha verde = rastro do robô;
- círculo branco com traço vermelho = robô e sua frente.

### Porta `SIM`

No modo `--sim`, a lista de portas do Arduino mostra **"SIM (Arduino simulado)"**. Ela já vem conectada
(use `--no-auto-connect` para testar a conexão manualmente). Sem `--sim`, a porta `SIM` não existe.

---

## 9. Frontend

Projeto React + TypeScript + Vite + Tailwind + shadcn/ui (o mesmo gerado pelo Lovable), na porta **8080**.

### Páginas

| Rota | Arquivo | Conteúdo |
|------|---------|----------|
| `/` | `pages/Index.tsx` | Painel completo |
| `/tablet` | `pages/TabletStatus.tsx` | Carinha: vermelha (desconectado), laranja (parado), verde (andando) |

### Painel principal

Tema claro ou escuro: na primeira visita segue o tema do sistema; o botão de sol/lua na barra do topo troca, e a escolha fica salva no navegador. Em telas largas, os sensores ficam à esquerda e os controles à direita. No tablet, os controles vão para baixo em duas colunas e, no celular, em uma.

- **Barra do topo (fixa)**: servidor, Arduino (porta), LiDAR 2D, C270, D435 e modo (manual/autônomo, andando/parado). Bolinha verde = ok, amarela = esperando, cinza = desligado. O botão **PARAR** fica sempre visível: para os motores e desliga o modo autônomo.
- **Mapa de pontos do LiDAR 2D**: vista de cima, frente para cima. Os pontos são coloridos pela distância (vermelho < 0,5 m, âmbar < 1 m, ciano mais longe). Os setores da navegação aparecem em verde ou vermelho. Tem zoom de 2/4/8 m e a opção **Rastro**, que mantém os últimos ~1 s de leituras. Embaixo: quantidade de pontos, taxa de atualização, ponto mais perto (distância e ângulo) e caminho livre à frente. Sem leituras, o painel mostra **"Aguardando o LiDAR 2D"** com a dica do que fazer.
- **Câmeras**: D435 em cima e, embaixo, a C270 (frontal), cada uma com seu status e sua tela de espera. As caixas do YOLO aparecem na câmera onde o objeto foi visto (switch do YOLO no canto).
- **Obstáculos à frente**: distâncias por setor (esquerda, centro, direita), no chão (LiDAR) e na altura (D435/YOLO).
- **Controle manual**: direcional (WASD/setas, Q/E giro, espaço para) ou por motor.
- **Modo autônomo**: switch, o que o robô está fazendo e a velocidade.
- **Esconder sensores**: cada câmera e o LiDAR têm um interruptor; desligado, o card some (só da tela, o backend segue lendo). Salvo no navegador.
- **Voz**: último comando de voz (do José ou do Chrome; `duplicate` = o outro reconhecedor chegou primeiro) e o botão do microfone do navegador. Dicionário em `comandos_voz.json`.
- **Arduino**: conexão serial e o guia de diagnóstico.

Se o backend cair, uma faixa amarela avisa e a página tenta reconectar a cada 3 s.

### Endereço do backend

`src/lib/ws.ts` usa o mesmo host da página: abrindo `http://localhost:8080` conecta em `ws://localhost:8765`;
abrindo `http://10.21.10.186:8080` conecta em `ws://10.21.10.186:8765`. Pode ser forçado com `VITE_WS_URL`.

### Supabase

O projeto do Lovable vinha com um cliente Supabase que **não era usado** por nenhuma página. Foi removido, junto
com o `.env`. Nada depende de internet para funcionar.

---

## 10. Protocolo WebSocket (mensagens)

Endereço: `ws://<host>:8765`. Todas as mensagens são JSON com um campo `type`.

### Do navegador para o backend

| `type` | Campos | Efeito |
|--------|--------|--------|
| `discover_ports` | — | Responde `ports_list` |
| `connect_serial` | `port` (ex.: `/dev/ttyUSB0` ou `SIM`) | Conecta ao Arduino; responde `serial_status` |
| `disconnect_serial` | — | Para os motores, desconecta, desliga o autônomo |
| `move` | `m1`, `m2`, `m3` (−255..255) | Comando direto nos motores |
| `move` | `direction`, `speed` | `forward`, `backward`, `left`, `right`, `rotate_left`, `rotate_right`, `stop` |
| `set_autonomous` | `enabled`, `speed` (opcional) | Liga/desliga o modo autônomo (desligar = `stop`) |
| `set_autonomous_speed` | `speed` | Velocidade base do autônomo |
| `toggle_yolo` | `enabled` | Liga/desliga o YOLO (carrega o modelo na primeira vez) |
| `move` com `hold: true` | `m1, m2, m3, hold` | Movimento "segurando" (celular): precisa ser repetido a cada < 0,6 s (`HOLD_TIMEOUT_S`), senão o backend para os motores |
| `set_lite` | `enabled`, `camera` | Esta conexão passa a receber o `sensor_data` sem `camera_image`, `realsense_image` e `lidar_scan`; com `camera: true` mantém só a `camera_image` (preview do celular) |
| `drive` | `key`, `speed`, `hold`, `soft` | Teclado numérico: `key` 1-9 (8 direções; **5 = parar**) ou `cw`/`ccw` (giro). `speed` é o nível de velocidade (60-100, padrão 60). O backend calcula o PWM (`backend/kinematics.py`, calibração em `backend/calibracao_robo.json`) |
| `set_key_pwm` | `key`, `pwm`, `espelhar` | Ajusta à mão o PWM de uma tecla no nível 60 (`pwm: [m1, m2, m3]`; `null` volta à conta). Cada motor: 0 ou 50-100. `espelhar: true` põe o inverso na tecla oposta. No `--sim` nada é gravado. A mensagem `calibration` traz `teclas` (ajustadas) e `tabela` (o que cada tecla envia agora) |
| `get_calibration` / `set_calibration` / `reset_calibration` | `ganhos[3]`, `correcao_lateral`, `correcao_giro` | Calibração dos motores ao vivo; o backend responde `calibration` (e `calibration_error` se recusar, ex.: mais de 2:1 entre motores) |
| `move` com `soft: true` | `m1, m2, m3 = 0, soft` | Soltou o botão: o robô freia (ABS, `BRAKE_S` = 1 s, cai a `BRAKE_FACTOR` = metade) e para. Sem `soft`, `0,0,0` corta na hora. Mudar de direção durante um movimento também freia antes de virar |
| `robot_face_heartbeat` | — | Marca o tablet como conectado (expira em 5 s) |
| `follow` | `action: "start"`, `move` | "Me siga": trava na pessoa mais perto do centro da imagem (troca se já seguia outra). `move: false` = só trava e mostra |
| `follow` | `action: "stop"` | Larga a pessoa e para |
| `follow_view` | `enabled` | Esta tela quer ver a pessoa: o verpessoa analisa quadros mesmo sem estar seguindo. Com `set_lite`, o `follow_image` continua chegando |
| `voice_command` | `command: "me_segue"` | O mesmo que `follow` + `start`; responde `status: "no_follower"` se o verpessoa não estiver rodando |

### Do backend para o navegador

**Ao conectar**, o backend envia o estado atual: `ports_list`, `serial_status`, `autonomous_status` e
`yolo_status` (os dois com `initial: true`, para a interface não mostrar avisos).

| `type` | Campos |
|--------|--------|
| `ports_list` | `ports`: lista de portas (sem a do LiDAR; `SIM` no modo simulado) |
| `serial_status` | `connected`, `port`, `initial?` |
| `autonomous_status` | `enabled` |
| `yolo_status` | `enabled`, `error?`, `initial?` |
| `sensor_data` | ver abaixo, 10 vezes por segundo |
| `follow_status` | `follower`, `enabled`, `move`, `state`, `event?` (`locking`, `locked`, `no_person`, `lost`, `stopped`, `voice_stop`, `manual`, `follower_online`, `follower_offline`), `reason?`, `target_generation?`, `initial?` |

### Campos de `sensor_data`

| Campo | Quando vem | Conteúdo |
|-------|------------|----------|
| `timestamp` | sempre | tempo do backend |
| `robot_moving` | sempre | se o robô está andando |
| `tablet_connected` | sempre | se o tablet mandou heartbeat nos últimos 5 s |
| `sensors_status` | sempre | `{camera, realsense, lidar}` com `online`, `name`, `kind` (`usb`, `realsense`, `ld06`, `rplidar`, `sim`), `port` |
| `tracking_mode` | sempre | `basic`, `yolo` ou `error` |
| `camera_image` | com câmera | JPEG em base64 da câmera principal (C270, ou a D435 se for a única) |
| `realsense_image` | com D435 | JPEG em base64 da D435 |
| `lidar_scan` | com LiDAR | `{angles: [graus], ranges: [metros]}`, até 360 pontos |
| `ground_obstacles` | com LiDAR | `{left, center, right, distances: {left, center, right}, path_distance, sensor: "LIDAR2D"}` |
| `height_obstacles` | com D435 ou YOLO | mesmo formato dos setores |
| `tracked_objects` | com YOLO ou D435 | lista de `{id, bbox: {x,y,w,h}, centroid: {x,y}, class_name, confidence, camera, depth, position_3d}` |
| `navigation_status` | modo autônomo | `{active, direction, speed, reason, detection: {mode, sensor, obstacles, distances}}`; ao desligar vem `{active: false}` |
| `navigation` | modo autônomo | igual a `navigation_status` (mantido por compatibilidade) |
| `person_follow` | verpessoa conectado ou tela vendo | `{follower, enabled, move, state, confirmed, target_generation, identity_score, target: {bbox, bearing_rad, distance_m, distance_source}, candidates: [{track_id, bbox, confidence, target, distance_m}], action: {direction, level, reason}, fps, age_ms, frame_id, width, height}` |
| `follow_image` | quadro novo analisado | JPEG (base64) do quadro exato a que as caixas do `person_follow` se referem |

### Exemplo: controlar o robô por um script

```python
import asyncio, json, websockets

async def main():
    async with websockets.connect("ws://localhost:8765", max_size=2**22) as ws:
        await ws.send(json.dumps({"type": "move", "direction": "forward", "speed": 120}))
        await asyncio.sleep(1)
        await ws.send(json.dumps({"type": "move", "direction": "stop"}))

asyncio.run(main())
```

---

## 11. Arduino e cinemática

O `.ino` não mudou. Serial a **9600 baud**, uma linha por comando: `m1,m2,m3\n` (−255 a 255).

| Movimento | M1 | M2 | M3 | Tecla |
|-----------|----|----|----|-------|
| Frente | −v | 0 | +v | W / ↑ |
| Trás | +v | 0 | −v | S / ↓ |
| Esquerda | 0 | −v | +v | A / ← |
| Direita | 0 | +v | −v | D / → |
| Giro horário | +v | +v | +v | E |
| Giro anti-horário | −v | −v | −v | Q |
| Parar | 0 | 0 | 0 | Espaço |

No controle direcional, o giro usa 60% da velocidade escolhida. Pinos: M1 = 10/11, M2 = 6/9, M3 = 3/5 (PWM), enables em 2, 4, 7, 8, 12, 13.

---

## 12. Testes

```bash
./test.sh
```

Ou só o backend: `cd backend && ~/L515/bin/python -m unittest discover -s tests -v`.

| Arquivo | O que testa |
|---------|-------------|
| `test_lidar_protocols.py` | Tabela CRC do LD06 (confere com o datasheet), pacotes com lixo/cortados/CRC errado, volta passando por 0°; amostras do RPLIDAR e ressincronização; conversão de ângulos (horário → robô, offset, flip, leituras inválidas) |
| `test_navigation.py` | Setores do LiDAR, corredor, junção de sensores, altura e tracker da D435 (profundidade sintética), decisões do navegador, Arduino simulado igual ao `.ino`, direções dos comandos; **teste em malha fechada**: o navegador dirige o robô simulado por 3 minutos partindo de 3 pontos diferentes — precisa andar, explorar e **não bater nenhuma vez** |
| `test_server.py` | Sobe o backend `--sim` de verdade e conversa por WebSocket com as mesmas mensagens do frontend: estado inicial, imagem JPEG válida, LiDAR, direção manual (o robô anda para onde aponta), modo autônomo e parada de emergência, desconectar/reconectar o Arduino, porta inexistente, mensagens inválidas, tablet, parada ao fechar o navegador |
| `test_person_follow.py` | Controlador do "me siga" (gira em pulsos, histerese da distância, travas, procura) e o backend `--sim` com um verpessoa de mentira: o robô vira, anda até ~1,2 m da "pessoa" do simulador e para; para sozinho se o verpessoa trava ou cai; manual assume; "só travar" não anda; a tela recebe o quadro analisado |
| `test_yolo.py` | YOLO de verdade na foto de exemplo do ultralytics (ônibus com pessoas), com câmera sem profundidade: as pessoas recebem a distância do LiDAR certa conforme o lado da imagem |
| frontend | `tsc` (tipos) e `vite build` |

Resultado atual: **29 testes OK** e frontend compilando.

### Teste manual sugerido no simulador

1. `./start.sh --sim`
2. Aperte W por um instante e depois Espaço: na câmera, o robô anda; no mini-mapa, aparece o rastro.
3. Ligue **Modo Autônomo**: o robô passeia pela sala desviando das caixas; o painel mostra "Avançando" / "Girando".
4. Ligue **YOLO Tracking**: o modelo carrega (alguns segundos). Os objetos simulados são formas simples e
   normalmente o YOLO não reconhece nada neles — isso é esperado. Com a webcam real, aponte para uma pessoa.
5. Clique em **Parada de Emergência**: o robô para.

---

## 13. Colocando no robô real (checklist)

1. **Permissão nas portas seriais** (uma vez): `sudo usermod -aG dialout $USER` e relogar.
2. Conectar Arduino, C270 e LiDAR. Conferir:
   ```bash
   ls /dev/ttyUSB* /dev/ttyACM*      # Arduino e LiDAR
   v4l2-ctl --list-devices           # C270
   ```
3. `./start.sh`. No terminal aparece o resumo:
   ```
   SENSORES:
     Câmera: C270
     RealSense: D435
     LiDAR:  LD06 em /dev/ttyUSB1
   ```
4. Se o LiDAR não for achado: `./start.sh --lidar ld06 --lidar-port /dev/ttyUSB1` (ou `rplidar`).
5. **Calibrar o ângulo do LiDAR:** coloque uma caixa bem na frente do robô e veja o radar na interface.
   A caixa deve aparecer **para cima**. Se aparecer de lado ou atrás, ajuste `--lidar-offset` (ex.: `90`, `180`, `-90`).
   Se esquerda e direita estiverem trocadas, use `--lidar-flip`.
6. Na interface, escolha a porta do Arduino e conecte.
7. Teste o controle manual com **velocidade baixa** e o robô suspenso (rodas sem tocar o chão).
8. Teste o modo autônomo num espaço aberto, com alguém perto da parada de emergência.

---

## 14. Solução de problemas

| Problema | Causa provável / solução |
|----------|--------------------------|
| "Servidor Python: Desconectado" | Backend não subiu; veja o erro no terminal do `start.sh` |
| Porta serial não aparece | Cabo, ou falta de permissão (grupo `dialout`, item 1 do checklist) |
| "está sendo usada pelo LiDAR" | Escolheu a porta do LiDAR para o Arduino; escolha a outra |
| LiDAR não detectado | Passe `--lidar` e `--lidar-port`; confira a velocidade (`--lidar-baud`) |
| Radar girado ou espelhado | `--lidar-offset` / `--lidar-flip` |
| Webcam errada (ex.: a do notebook) | `--camera-device /dev/videoN` (veja `v4l2-ctl --list-devices`) |
| D435 não aparece | Use uma porta USB 3 (azul) e teste com `realsense-viewer`; `./start.sh --realsense on` força a tentativa e mostra o erro |
| YOLO demora para ligar | Normal na primeira vez (carrega o modelo); se `yolov8n.pt` faltar, o ultralytics baixa (precisa de internet) |
| Tablet não conecta | `./start.sh --lan` e abrir `http://<ip>:8080/tablet` na mesma rede |
| Porta 8080 ocupada | Outro `start.sh`/Vite rodando: feche-o (`pkill -f vite`) |
| "Me siga" responde "verpessoa não está rodando" | Suba com `./start.sh --seguir` (seção 16) e espere "verpessoa conectado" no terminal |
| "Ninguém para seguir" | Ninguém confirmado na imagem: fique de frente para a câmera, perto da linha tracejada do centro |
| Robô vira de um lado para o outro ao seguir | `--follow-turn-rate` alto demais para o robô: diminua (ex.: `60`) |
| Distância "sem medida" | O LiDAR não pegou a pessoa dentro da caixa: confira `--lidar-offset`, ou use a D435 (`--follow-camera realsense`) |
| Robô gira sem parar no autônomo | Algo (ou o próprio robô/suporte) aparece no corredor do LiDAR; veja no radar se há pontos colados no centro e, se for o chassi, aumente o filtro mínimo ou ajuste a montagem |

---

## 15. Próximos passos sugeridos

- **Repetir o comando manual** enquanto a tecla estiver pressionada (e parar ao soltar), em vez de um comando por toque — mais seguro.
- **Watchdog no Arduino**: parar os motores se não chegar comando em ~0,5 s (protege contra queda do notebook/USB).
- **Mapa (SLAM)** com o LiDAR 2D, por exemplo com ROS 2 (já existe `~/ros2_ws`) ou uma biblioteca Python como BreezySLAM.
- **Odometria**: encoders nas rodas permitiriam saber a posição real do robô (hoje só o simulador sabe).
- **Ajuste fino da navegação** com o robô real: `safe_distance`, velocidades de giro e `corridor_half_width`.

---

## 16. Seguir uma pessoa ("José, me siga")

A pessoa é reconhecida pelo projeto **verpessoa** (`person_following`, de frente e de costas), que roda num processo
separado, no venv dele, e se conecta neste backend como mais um cliente WebSocket (como o José). O backend continua
dono dos sensores e dos motores: ele manda a imagem e o LiDAR, recebe onde está a pessoa e decide o movimento.

```
câmera + LiDAR ──follow_frame──▶ verpessoa ──follow_observation──▶ FollowController ──▶ Arduino
(backend)                        YOLO + ByteTrack + OSNet ReID       (backend)
```

### O que vem do verpessoa

- **Detecção** (YOLOv8n) e **rastreamento** (ByteTrack) das pessoas na imagem.
- **Identidade (ReID, OSNet)**: no "me siga" ele guarda a aparência da pessoa travada e vai juntando vistas novas
  (de lado, de costas) enquanto ela continua no mesmo rastro. Se ela sai da imagem e volta, é reconhecida pela
  aparência; outra pessoa parecida demais (margem de ambiguidade) não é aceita.
- **Estados**: `NO_TARGET` → `TRACKING` → `TEMPORARILY_LOST` / `SEARCHING` → `LOST` (60 s sem vê-la). Em `LOST` o
  backend larga a pessoa e é preciso pedir "me siga" de novo.
- **Distância**: pela D435 (profundidade) quando ela é a câmera do "me siga"; senão, pelos pontos do LiDAR que caem
  dentro da caixa da pessoa (o grupo mais perto, normalmente as pernas).

Só um quadro por vez vai para o verpessoa (ele pede o próximo com `follow_ready`): na CPU ele analisa uns 3 a 9
quadros por segundo, e um quadro nunca fica esperando na fila.

### O que o backend decide (`person_follow.py`)

| Situação | Movimento |
|----------|-----------|
| Pessoa travada mais de 12° para o lado | Gira **um pulso** do tamanho do ângulo (`--follow-turn-rate` graus/s), para e espera uma imagem tirada depois de parar |
| De frente, mais longe que `--follow-distance` + 0,25 m | Anda para frente (nível 60, até 80 quando longe) até `--follow-distance` (1,2 m) |
| Sem distância medida | Só gira para ela; não avança |
| Algo no corredor à frente a menos de 0,45 m (LiDAR/D435) | Não anda |
| Qualquer pessoa na imagem (a seguida ou outra) a menos de `--follow-min-distance` + 0,1 m | Não anda (zona de 1 m, abaixo) |
| Observação com mais de 1 s (verpessoa travou/caiu) | Para |
| Perdeu a pessoa pela borda da imagem | Procura girando de 30° em 30° para aquele lado, até 180°, e espera |
| `LOST`, "pare", PARAR, controle manual, modo autônomo | Larga a pessoa e para |

Os pulsos existem porque a imagem chega atrasada (~0,1-0,3 s): girar direto olhando uma imagem velha faz o robô
passar do ponto e ficar oscilando.

#### Zona de 1 m em volta das pessoas

O robô nunca anda para frente se isso o deixar a menos de `--follow-min-distance` (1 m) + 0,1 m de folga de
**qualquer** pessoa que o verpessoa detectou no quadro, e não só da seguida. Para cada caixa de pessoa a
distância usada é a **menor** entre:

1. a do verpessoa (LiDAR ou profundidade da D435 no quadro analisado), menos o quanto o robô andou desde a foto
   (`--follow-speed`);
2. a do LiDAR **desta volta do loop** (10 Hz, sem o atraso da inferência) na faixa de ângulos da caixa ±4°;
3. sem nenhuma das duas, uma estimativa pela altura da caixa (pessoa de 1,7 m). Caixa cortada embaixo (pés fora
   da imagem) conta como pessoa encostada: não anda até o LiDAR ou a profundidade medirem.

Se o LiDAR vê algo bem mais perto (0,5 m) do que a pessoa seguida dentro da caixa dela, é outra coisa ou outra
pessoa **entre** os dois: entra na zona do mesmo jeito. Se a pessoa vem até o robô, ele não recua, só fica parado.
A tela Ver pessoa mostra a distância da pessoa mais perto.

Limite: só conta quem a câmera vê (~60° à frente). Como o robô só anda para frente, quem está no caminho dele está
na imagem; alguém que chegue pelo lado, fora da câmera, só é parado pela trava geral do corredor (0,45 m).

### Ligar

Uma vez, no projeto verpessoa (ele precisa estar ao lado do `ras-2.0`, ou em `RAS_VERPESSOA_DIR`): crie o `.venv`
e baixe os modelos como no README dele (`python tools/prepare_model_assets.py`). Depois:

```bash
./start.sh --seguir --voz
```

| Opção do backend | Padrão | Para quê |
|------------------|--------|----------|
| `--follow-camera` | `auto` | `auto`/`camera`: a C270 com o LiDAR; `realsense`: a D435 com a profundidade |
| `--follow-distance` | `1.2` | Distância (m) em que o robô para |
| `--follow-min-distance` | `1.0` | Nunca chega mais perto que isso (m) de nenhuma pessoa |
| `--follow-speed` | `0.25` (no `--sim`, o do simulador) | m/s para frente no nível 80, para descontar o atraso da imagem |
| `--follow-turn-rate` | `90` (no `--sim`, o do simulador) | Graus/s que o robô gira no nível 60 |
| `--camera-height-above-lidar` | `0` | Altura (m) da câmera acima do plano do LiDAR |
| `--camera-forward-of-lidar` | `0` | Quanto (m) a câmera está à frente do LiDAR |
