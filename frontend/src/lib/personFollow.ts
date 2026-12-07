// "Ver pessoa" / "José, me siga": o que o backend manda sobre a pessoa reconhecida pelo verpessoa
// (YOLO + ByteTrack + OSNet ReID). Mensagens: `follow_status` (eventos) e, no `sensor_data`, `person_follow`
// (estado, caixas) e `follow_image` (o quadro exato que foi analisado, só quando chega um novo).
import { useCallback, useState } from "react";

export type Box = [number, number, number, number]; // x1, y1, x2, y2 em pixels do quadro

export interface FollowCandidate {
  track_id: number;
  bbox: Box;
  confidence: number;
  target: boolean;
  distance_m?: number | null;
  score?: number;
}

export interface FollowTarget {
  bbox: Box;
  bearing_rad: number; // positivo = pessoa à esquerda do robô
  distance_m: number | null;
  distance_source: string | null; // lidar | depth
}

export interface PersonFollow {
  follower: boolean; // o processo do verpessoa está conectado
  enabled: boolean; // "me siga" ligado
  move: boolean; // false: só trava e mostra
  action?: { direction: string; level: number; reason: string };
  fps?: number | null;
  state?: string;
  confirmed?: boolean;
  target_generation?: number | null;
  identity_score?: number | null;
  match?: { outcome: string; score: number | null; margin: number | null } | null;
  target?: FollowTarget | null;
  candidates?: FollowCandidate[];
  errors?: string[];
  processing_ms?: number | null;
  age_ms?: number | null;
  frame_id?: number;
  width?: number;
  height?: number;
  params?: { desired_distance: number; min_person_distance?: number };
  clearance?: number | null; // m: a pessoa (ou coisa na frente dela) mais perto, na última decisão
}

export interface FollowStatus {
  type: "follow_status";
  follower: boolean;
  enabled: boolean;
  move: boolean;
  state: string | null;
  event?: string;
  reason?: string;
  target_generation?: number;
  initial?: boolean;
}

export const STATE_LABEL: Record<string, string> = {
  NO_TARGET: "Ninguém travado",
  ACQUIRING: "Travando...",
  TRACKING: "Pessoa travada",
  TEMPORARILY_LOST: "Perdi de vista",
  SEARCHING: "Procurando a pessoa",
  LOST: "Pessoa perdida",
};

export const STATE_TONE: Record<string, string> = {
  NO_TARGET: "bg-slate-600 text-white",
  ACQUIRING: "bg-sky-600 text-white",
  TRACKING: "bg-emerald-600 text-white",
  TEMPORARILY_LOST: "bg-amber-500 text-black",
  SEARCHING: "bg-amber-500 text-black",
  LOST: "bg-red-600 text-white",
};

export const ACTION_LABEL: Record<string, string> = {
  forward: "Indo atrás",
  rotate_left: "Virando à esquerda",
  rotate_right: "Virando à direita",
  stop: "Parado",
};

// Aviso (toast) de cada evento do follow_status; null = não avisa
export const followEventToast = (
  status: FollowStatus,
): { title: string; description: string; variant?: "destructive" } | null => {
  switch (status.event) {
    case "locked":
      return { title: "👣 Travado na pessoa", description: status.enabled && status.move ? "Seguindo. Diga \"pare\" para parar." : "Só travado: o robô não anda." };
    case "no_person":
      return { title: "Ninguém para seguir", description: "Fique de frente para a câmera, perto do centro da imagem, e peça de novo.", variant: "destructive" };
    case "follower_offline":
      return { title: "Seguir pessoa indisponível", description: "O verpessoa não está rodando. Inicie com ./start.sh --seguir.", variant: "destructive" };
    case "follower_online":
      return { title: "Seguir pessoa pronto", description: "Reconhecimento de pessoas (verpessoa) conectado." };
    case "lost":
      return { title: "Perdi a pessoa", description: "Ficou tempo demais sem vê-la. Peça \"me siga\" de novo.", variant: "destructive" };
    case "stopped":
    case "voice_stop":
    case "manual":
    case "no_clients":
      return { title: "Parou de seguir", description: status.event === "manual" ? "O controle manual assumiu." : "O robô largou a pessoa." };
    default:
      return null;
  }
};

/** Estado do "ver pessoa" a partir das mensagens do backend; `handle` devolve true se a mensagem era dele. */
export const usePersonFollow = (onStatus?: (status: FollowStatus) => void) => {
  const [follow, setFollow] = useState<PersonFollow>();
  const [image, setImage] = useState<string>();
  const [follower, setFollower] = useState(false);

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const handle = useCallback((data: any): boolean => {
    if (data?.type === "follow_status") {
      setFollower(!!data.follower);
      setFollow((prev) => (prev ? { ...prev, follower: !!data.follower, enabled: !!data.enabled, move: !!data.move } : prev));
      if (!data.follower) setImage(undefined);
      onStatus?.(data as FollowStatus);
      return true;
    }
    if (data?.type === "sensor_data") {
      if (data.person_follow) {
        setFollow(data.person_follow);
        setFollower(!!data.person_follow.follower);
      }
      if (data.follow_image) setImage(data.follow_image);
    }
    return false;
  }, [onStatus]);

  const reset = useCallback(() => {
    setFollow(undefined);
    setImage(undefined);
  }, []);

  return { follow, image, follower, handle, reset };
};

export const formatMeters = (value?: number | null) =>
  value == null ? "—" : `${value.toFixed(2).replace(".", ",")} m`;

export const bearingDegrees = (target?: FollowTarget | null) =>
  target ? Math.round((target.bearing_rad * 180) / Math.PI) : null;
