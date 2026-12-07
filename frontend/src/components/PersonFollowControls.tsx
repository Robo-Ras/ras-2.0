import { Button } from "@/components/ui/button";
import { Crosshair, Footprints, Hand } from "lucide-react";
import { ACTION_LABEL, bearingDegrees, formatMeters, type PersonFollow } from "@/lib/personFollow";

// Botões e leitura do "me siga": usados no card do painel e na tela cheia /pessoa
interface PersonFollowControlsProps {
  follow?: PersonFollow;
  follower: boolean; // verpessoa conectado
  connected: boolean; // backend conectado
  onStart: (move: boolean) => void;
  onStop: () => void;
  large?: boolean;
}

const Stat = ({ label, value }: { label: string; value: string }) => (
  <div className="min-w-0 rounded-md border border-border bg-muted/40 px-2.5 py-1.5">
    <div className="text-[11px] uppercase tracking-wide text-muted-foreground">{label}</div>
    <div className="truncate text-sm font-semibold tabular">{value}</div>
  </div>
);

export const PersonFollowControls = ({ follow, follower, connected, onStart, onStop, large = false }: PersonFollowControlsProps) => {
  const enabled = !!follow?.enabled;
  const action = follow?.action;
  const bearing = bearingDegrees(follow?.target);
  const distance = follow?.target?.distance_m;
  const canStart = connected && follower;
  const size = large ? "lg" : "default";

  let doing = "—";
  if (enabled && action) {
    doing = ACTION_LABEL[action.direction] ?? action.direction;
    if (action.reason) doing += ` · ${action.reason}`;
  } else if (!follower) {
    doing = "verpessoa desligado";
  } else {
    doing = "Não está seguindo";
  }

  return (
    <div className="space-y-3">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <Stat label="Distância" value={distance != null ? formatMeters(distance) : follow?.confirmed ? "sem medida" : "—"} />
        <Stat label="Ângulo" value={bearing != null ? `${bearing > 0 ? "←" : bearing < 0 ? "→" : ""} ${Math.abs(bearing)}°` : "—"} />
        <Stat
          label="Pessoa mais perto"
          value={follow?.clearance != null ? formatMeters(follow.clearance) : `${follow?.candidates?.length ?? 0} na imagem`}
        />
        <Stat label="Quadros/s" value={follow?.fps != null ? String(follow.fps).replace(".", ",") : "—"} />
      </div>
      <div
        className={`rounded-md border px-3 py-2 text-sm ${
          enabled ? "border-emerald-500/40 bg-emerald-500/10" : "border-border bg-muted/40 text-muted-foreground"
        }`}
      >
        {doing}
      </div>
      <div className="grid grid-cols-2 gap-2">
        {enabled ? (
          <Button size={size} variant="destructive" className="col-span-2" onClick={onStop}>
            <Hand className="mr-2 h-5 w-5" />
            Parar de seguir
          </Button>
        ) : (
          <>
            <Button size={size} onClick={() => onStart(true)} disabled={!canStart}>
              <Footprints className="mr-2 h-5 w-5" />
              Me siga
            </Button>
            <Button size={size} variant="outline" onClick={() => onStart(false)} disabled={!canStart}>
              <Crosshair className="mr-2 h-5 w-5" />
              Só travar
            </Button>
          </>
        )}
      </div>
      <p className="text-xs text-muted-foreground">
        &quot;Me siga&quot; (ou &quot;José, me siga&quot;) trava na pessoa mais perto da linha do centro e anda atrás dela até ~
        {formatMeters(follow?.params?.desired_distance ?? 1.2)}. &quot;Só travar&quot; mostra quem está travado sem mover o robô.
        Nunca chega a menos de {formatMeters(follow?.params?.min_person_distance ?? 1)} de nenhuma pessoa (câmera +
        LiDAR). &quot;Pare&quot;, PARAR ou qualquer comando manual largam a pessoa.
      </p>
    </div>
  );
};
