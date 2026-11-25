import { ScanFace } from "lucide-react";
import {
  STATE_LABEL,
  STATE_TONE,
  formatMeters,
  type FollowCandidate,
  type PersonFollow,
} from "@/lib/personFollow";

// O quadro que o verpessoa analisou, com as pessoas por cima: amarelo = pessoas vistas, verde = a pessoa travada.
// As caixas são do mesmo quadro da imagem (não da câmera ao vivo), então nunca ficam deslocadas.
interface PersonViewProps {
  follow?: PersonFollow;
  image?: string;
  className?: string;
  large?: boolean;
}

const TARGET = "#22c55e";
const OTHER = "#facc15";
const score = (value: number) => value.toFixed(2).replace(".", ",");

const candidateLabel = (c: FollowCandidate, follow: PersonFollow) => {
  if (c.target) {
    const parts = [`ALVO #${follow.target_generation ?? "?"}`];
    const distance = follow.target?.distance_m ?? c.distance_m;
    if (distance != null) parts.push(formatMeters(distance));
    if (follow.identity_score != null) parts.push(`ReID ${score(follow.identity_score)}`);
    return parts.join(" · ");
  }
  const parts = [`pessoa ${Math.round(c.confidence * 100)}%`];
  if (c.score != null) parts.push(`ReID ${score(c.score)}`);
  return parts.join(" · ");
};

export const PersonView = ({ follow, image, className = "", large = false }: PersonViewProps) => {
  const width = follow?.width ?? 640;
  const height = follow?.height ?? 480;
  const font = Math.max(12, Math.round(width / (large ? 40 : 34)));
  const state = follow?.state ?? "NO_TARGET";
  const candidates = follow?.candidates ?? [];

  return (
    <div
      className={`relative w-full overflow-hidden rounded-lg border border-border ${image ? "bg-black" : "bg-muted/60"} ${className}`}
      style={{ aspectRatio: `${width} / ${height}` }}
    >
      {image ? (
        <>
          <img src={`data:image/jpeg;base64,${image}`} alt="Quadro analisado pelo verpessoa" className="h-full w-full object-contain" draggable={false} />
          <svg className="pointer-events-none absolute inset-0 h-full w-full" viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="xMidYMid meet">
            {/* linha do centro: quem estiver mais perto dela é quem o "me siga" trava */}
            <line x1={width / 2} y1={0} x2={width / 2} y2={height} stroke="white" strokeOpacity="0.35" strokeDasharray="6 6" strokeWidth="1.5" />
            {[...candidates].sort((a, b) => Number(a.target) - Number(b.target)).map((c) => {
              const [x1, y1, x2, y2] = c.bbox;
              const color = c.target ? TARGET : OTHER;
              const label = candidateLabel(c, follow!);
              const labelY = y1 - font - 8 >= 0 ? y1 - font - 8 : y1 + 2;
              return (
                <g key={c.track_id}>
                  <rect x={x1} y={y1} width={x2 - x1} height={y2 - y1} fill="none" stroke={color} strokeWidth={c.target ? 5 : 2.5} rx="4" />
                  <rect x={x1} y={labelY} width={label.length * font * 0.6 + 12} height={font + 8} fill={color} rx="4" />
                  <text x={x1 + 6} y={labelY + font + 1} fill="#04121f" fontSize={font} fontWeight="bold">
                    {label}
                  </text>
                </g>
              );
            })}
          </svg>
          <div className={`absolute left-2 top-2 rounded-md px-2 py-1 text-xs font-semibold shadow ${large ? "sm:text-sm" : ""} ${STATE_TONE[state] ?? STATE_TONE.NO_TARGET}`}>
            {STATE_LABEL[state] ?? state}
            {follow?.target_generation ? ` · #${follow.target_generation}` : ""}
          </div>
        </>
      ) : (
        <div className="flex h-full flex-col items-center justify-center gap-2 p-6 text-center text-muted-foreground">
          <ScanFace className="h-8 w-8" />
          {follow?.follower || follow === undefined ? (
            <>
              <p className="font-medium text-foreground">Aguardando o reconhecimento</p>
              <p className="text-sm">O primeiro quadro chega em instantes (precisa de uma câmera ligada).</p>
            </>
          ) : (
            <>
              <p className="font-medium text-foreground">Reconhecimento de pessoas desligado</p>
              <p className="text-sm">
                Inicie com <code className="rounded bg-muted px-1">./start.sh --seguir</code> (projeto verpessoa).
              </p>
            </>
          )}
        </div>
      )}
    </div>
  );
};
