import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { Maximize2, ScanFace } from "lucide-react";
import { PersonView } from "@/components/PersonView";
import { PersonFollowControls } from "@/components/PersonFollowControls";
import type { PersonFollow } from "@/lib/personFollow";

interface PersonFollowCardProps {
  follow?: PersonFollow;
  image?: string;
  follower: boolean;
  connected: boolean;
  view: boolean; // mostrar a imagem (liga a percepção mesmo sem estar seguindo)
  onViewChange: (view: boolean) => void;
  onStart: (move: boolean) => void;
  onStop: () => void;
}

export const PersonFollowCard = ({ follow, image, follower, connected, view, onViewChange, onStart, onStop }: PersonFollowCardProps) => (
  <Card>
    <CardHeader className="pb-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <CardTitle className="flex items-center gap-2 text-base">
            <ScanFace className="h-5 w-5 text-primary" />
            Ver pessoa
          </CardTitle>
          <CardDescription>
            {follower ? "Reconhecimento de frente e de costas (verpessoa)" : "verpessoa desligado (./start.sh --seguir)"}
          </CardDescription>
        </div>
        <div className="flex items-center gap-3">
          <a
            href="/pessoa"
            target="_blank"
            rel="noreferrer"
            className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
            title="Abrir a tela 'Ver pessoa' (tela cheia)"
          >
            <Maximize2 className="h-4 w-4" />
            Tela cheia
          </a>
          <Switch checked={view} onCheckedChange={onViewChange} aria-label="Mostrar a imagem da pessoa" title={view ? "Esconder a imagem" : "Mostrar a imagem"} />
        </div>
      </div>
    </CardHeader>
    <CardContent className="space-y-3">
      {view && <PersonView follow={follow} image={image} />}
      <PersonFollowControls follow={follow} follower={follower} connected={connected} onStart={onStart} onStop={onStop} />
    </CardContent>
  </Card>
);
