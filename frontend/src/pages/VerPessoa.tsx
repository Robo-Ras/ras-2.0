import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ArrowLeft, OctagonX, ScanFace } from "lucide-react";
import { PersonView } from "@/components/PersonView";
import { PersonFollowControls } from "@/components/PersonFollowControls";
import { useToast } from "@/hooks/use-toast";
import { followEventToast, usePersonFollow, type FollowStatus } from "@/lib/personFollow";
import { getWsUrl } from "@/lib/ws";

// Tela "Ver pessoa" (http://localhost:8080/pessoa): o quadro analisado pelo verpessoa em tamanho grande, quem está
// travado e os botões do "me siga". Conexão própria em modo leve: recebe só o estado e a imagem da pessoa.
type LinkState = "connecting" | "online" | "offline";

const VerPessoa = () => {
  const [link, setLink] = useState<LinkState>("connecting");
  const [arduino, setArduino] = useState<string | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const { toast } = useToast();

  const onStatus = useCallback(
    (status: FollowStatus) => {
      if (status.initial) return;
      const message = followEventToast(status);
      if (message) toast(message);
    },
    [toast],
  );
  const { follow, image, follower, handle, reset } = usePersonFollow(onStatus);
  const handleRef = useRef(handle);
  handleRef.current = handle;

  const send = useCallback((message: object) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(message));
      return true;
    }
    return false;
  }, []);

  useEffect(() => {
    let closed = false;
    let reconnect: ReturnType<typeof setTimeout> | undefined;
    const connect = () => {
      setLink("connecting");
      const ws = new WebSocket(getWsUrl());
      wsRef.current = ws;
      ws.onopen = () => {
        setLink("online");
        ws.send(JSON.stringify({ type: "set_lite", enabled: true })); // sem câmeras nem LiDAR do painel
        ws.send(JSON.stringify({ type: "follow_view", enabled: true })); // a percepção roda enquanto esta tela estiver aberta
      };
      ws.onmessage = (event) => {
        const data = JSON.parse(event.data);
        if (data.type === "serial_status") setArduino(data.connected ? data.port ?? "ok" : null);
        handleRef.current(data);
      };
      ws.onclose = () => {
        setLink("offline");
        reset();
        if (!closed) reconnect = setTimeout(connect, 2000);
      };
    };
    connect();
    return () => {
      closed = true;
      clearTimeout(reconnect);
      wsRef.current?.close();
    };
  }, [reset]);

  const start = (move: boolean) => send({ type: "follow", action: "start", move });
  const stopFollowing = () => send({ type: "follow", action: "stop" });
  const emergency = () => {
    send({ type: "follow", action: "stop" });
    send({ type: "drive", key: 5 }); // corta os motores na hora
    send({ type: "set_autonomous", enabled: false });
  };

  const status =
    link === "online" ? (arduino ? `Arduino ${arduino}` : "Arduino desconectado (só mostra)") : link === "connecting" ? "Conectando..." : "Sem conexão com o robô";
  const tone = link === "online" && arduino ? "bg-emerald-400" : link === "online" ? "bg-amber-400" : "bg-red-500";

  return (
    <div className="flex min-h-[100dvh] flex-col">
      <header className="flex items-center justify-between gap-3 border-b border-border px-4 py-2">
        <div className="flex min-w-0 items-center gap-3">
          <Link to="/" className="text-muted-foreground hover:text-foreground" title="Voltar ao painel">
            <ArrowLeft className="h-5 w-5" />
          </Link>
          <div className="min-w-0">
            <h1 className="flex items-center gap-2 text-base font-bold leading-tight">
              <ScanFace className="h-5 w-5 text-primary" />
              Ver pessoa
            </h1>
            <div className="flex items-center gap-1.5 truncate text-xs text-muted-foreground">
              <span className={`h-2 w-2 shrink-0 rounded-full ${tone}`} />
              {status}
              {link === "online" && <span>· verpessoa {follower ? "conectado" : "desligado"}</span>}
            </div>
          </div>
        </div>
        <button
          onClick={emergency}
          disabled={link !== "online"}
          className="flex h-10 shrink-0 items-center gap-1.5 rounded-xl bg-destructive px-3.5 text-sm font-bold tracking-wide text-destructive-foreground active:opacity-80 disabled:opacity-40"
        >
          <OctagonX className="h-5 w-5" />
          PARAR
        </button>
      </header>

      <main className="mx-auto grid w-full max-w-[1600px] flex-1 items-start gap-4 p-4 lg:grid-cols-[minmax(0,1fr)_360px]">
        <PersonView follow={follow} image={image} large className="max-h-[calc(100dvh-7rem)]" />
        <PersonFollowControls
          follow={follow}
          follower={follower}
          connected={link === "online"}
          onStart={start}
          onStop={stopFollowing}
          large
        />
      </main>
    </div>
  );
};

export default VerPessoa;
