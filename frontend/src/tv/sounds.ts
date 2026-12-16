import { useCallback, useEffect, useRef, useState } from "react";
import cashUrl from "../assets/sounds/cash-register.mp3";
import rainUrl from "../assets/sounds/money-rain.mp3";
import amazonUrl from "../assets/sounds/amazon.mp3";
import mlUrl from "../assets/sounds/mercado-livre.mp3";
import shopeeUrl from "../assets/sounds/shopee.wav";
import tiktokUrl from "../assets/sounds/tiktok.wav";

// level nivela os arquivos entre si (uns foram gravados bem mais altos que outros)
const SOUNDS = {
  cash: { url: cashUrl, level: 1 },
  rain: { url: rainUrl, level: 1 },
  ml: { url: mlUrl, level: 0.55 },
  shopee: { url: shopeeUrl, level: 1 },
  amazon: { url: amazonUrl, level: 1 },
  tiktok: { url: tiktokUrl, level: 0.7 },
} as const;
export type SoundKind = keyof typeof SOUNDS;

const CHANNEL_SOUND: Record<string, SoundKind> = {
  "Mercado Livre": "ml", Shopee: "shopee", Amazon: "amazon", "Tiktok Shop": "tiktok",
};
const MAX_QUEUED_SALES = 5; // evita uma sequência longa depois de uma reconexão
const STUCK_MS = 8000; // nenhum som passa de 4 s: se não terminou até aqui, segue para o próximo

/** Primeiro o dinheiro (abaixo do corte = caixa registradora; a partir dele = chuva de dinheiro), depois o canal. */
export function soundsFor(marketplace: string, valueC: number, thresholdC: number): SoundKind[] {
  const money: SoundKind = valueC >= thresholdC ? "rain" : "cash";
  const channel = CHANNEL_SOUND[marketplace];
  return channel ? [money, channel] : [money];
}

/** Toca um som e só resolve quando ele termina. Rejeita se o navegador bloquear o áudio. */
function playToEnd(kind: SoundKind, volume: number): Promise<void> {
  return new Promise((resolve, reject) => {
    const audio = new Audio(SOUNDS[kind].url);
    audio.volume = Math.max(0, Math.min(1, volume)) * SOUNDS[kind].level;
    const stuck = window.setTimeout(resolve, STUCK_MS);
    const finish = (then: () => void) => { window.clearTimeout(stuck); then(); };
    audio.onended = () => finish(resolve);
    audio.onerror = () => finish(resolve); // arquivo com problema: pula, sem travar a fila
    audio.play().catch((e: unknown) => finish(() => reject(e)));
  });
}

function audioLikelyBlocked(): boolean {
  try {
    const Ctx = window.AudioContext ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!Ctx) return false;
    const ctx = new Ctx();
    const blocked = ctx.state === "suspended";
    void ctx.close();
    return blocked;
  } catch {
    return false;
  }
}

/**
 * Toca os sons das vendas novas. Navegadores bloqueiam áudio até a primeira interação com a
 * página (exceto quiosques com autoplay liberado, como o Fully Kiosk). Quando bloqueado,
 * `blocked` fica true e a TV pede para apertar OK no controle uma vez.
 */
export function useSaleSounds(enabled: boolean, volume: number) {
  const [blocked, setBlocked] = useState(false);
  const volumeRef = useRef(volume);
  volumeRef.current = volume;

  useEffect(() => {
    if (enabled && audioLikelyBlocked()) setBlocked(true);
    const unlock = () => {
      setBlocked((wasBlocked) => {
        // Toca dentro do próprio gesto: é isso que libera o áudio no navegador
        if (wasBlocked) void playToEnd("cash", volumeRef.current).catch(() => undefined);
        return false;
      });
    };
    window.addEventListener("keydown", unlock);
    window.addEventListener("pointerdown", unlock);
    return () => {
      window.removeEventListener("keydown", unlock);
      window.removeEventListener("pointerdown", unlock);
    };
  }, [enabled]);

  const queue = useRef<SoundKind[][]>([]);
  const running = useRef(false);

  /** Uma lista de sons por venda. Tudo em fila: nunca dois sons ao mesmo tempo, mesmo com vendas juntas. */
  const play = useCallback(async (sales: SoundKind[][]) => {
    queue.current = [...queue.current, ...sales].slice(0, MAX_QUEUED_SALES);
    if (running.current) return;
    running.current = true;
    try {
      for (let sale = queue.current.shift(); sale; sale = queue.current.shift()) {
        for (const kind of sale) {
          try {
            await playToEnd(kind, volumeRef.current);
          } catch (e) {
            if (e instanceof DOMException && e.name === "NotAllowedError") {
              setBlocked(true);
              queue.current = []; // sem áudio liberado, não acumula vendas antigas
              return;
            }
          }
        }
      }
    } finally {
      running.current = false;
    }
  }, []);

  return { blocked, play };
}
