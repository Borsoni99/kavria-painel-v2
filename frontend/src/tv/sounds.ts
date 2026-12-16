import { useCallback, useEffect, useRef, useState } from "react";
import cashUrl from "../assets/sounds/cash-register.mp3";
import rainUrl from "../assets/sounds/money-rain.mp3";
import cashAmazon from "../assets/sounds/vendas/cash-amazon.wav";
import cashMl from "../assets/sounds/vendas/cash-ml.wav";
import cashShopee from "../assets/sounds/vendas/cash-shopee.wav";
import cashTiktok from "../assets/sounds/vendas/cash-tiktok.wav";
import rainAmazon from "../assets/sounds/vendas/rain-amazon.wav";
import rainMl from "../assets/sounds/vendas/rain-ml.wav";
import rainShopee from "../assets/sounds/vendas/rain-shopee.wav";
import rainTiktok from "../assets/sounds/vendas/rain-tiktok.wav";

// Dinheiro + marketplace num arquivo só (volumes já nivelados): na TV, o segundo de dois áudios
// separados podia não tocar. Os originais de cada canal ficam em assets/sounds.
const SALE_SOUND: Record<string, { cash: string; rain: string }> = {
  "Mercado Livre": { cash: cashMl, rain: rainMl },
  Shopee: { cash: cashShopee, rain: rainShopee },
  Amazon: { cash: cashAmazon, rain: rainAmazon },
  "Tiktok Shop": { cash: cashTiktok, rain: rainTiktok },
};
const TEST_KEYS = Object.keys(SALE_SOUND); // teclas 1 a 4 na página da TV tocam o som de cada canal
const MAX_QUEUED_SALES = 5; // evita uma sequência longa depois de uma reconexão
const STUCK_MS = 12000; // nenhum som passa de 8 s: se não terminou até aqui, segue para o próximo

/** Venda abaixo do corte = caixa registradora; a partir do corte = chuva de dinheiro. Depois, o som do canal. */
export function soundFor(marketplace: string, valueC: number, thresholdC: number): string {
  const money = valueC >= thresholdC ? "rain" : "cash";
  return SALE_SOUND[marketplace]?.[money] ?? (money === "rain" ? rainUrl : cashUrl);
}

/** Toca um som e só resolve quando ele termina. Rejeita se o navegador bloquear o áudio. */
function playToEnd(url: string, volume: number): Promise<void> {
  return new Promise((resolve, reject) => {
    const audio = new Audio(url);
    audio.volume = Math.max(0, Math.min(1, volume));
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
        if (wasBlocked) void playToEnd(cashUrl, volumeRef.current).catch(() => undefined);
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

  const queue = useRef<string[]>([]);
  const running = useRef(false);

  /** Um som por venda, em fila: nunca dois ao mesmo tempo, mesmo com vendas juntas. */
  const play = useCallback(async (urls: string[]) => {
    queue.current = [...queue.current, ...urls].slice(0, MAX_QUEUED_SALES);
    if (running.current) return;
    running.current = true;
    try {
      for (let url = queue.current.shift(); url; url = queue.current.shift()) {
        try {
          await playToEnd(url, volumeRef.current);
        } catch (e) {
          if (e instanceof DOMException && e.name === "NotAllowedError") {
            setBlocked(true);
            queue.current = []; // sem áudio liberado, não acumula vendas antigas
          }
        }
      }
    } finally {
      running.current = false;
    }
  }, []);

  useEffect(() => {
    const test = (e: KeyboardEvent) => {
      const channel = TEST_KEYS[Number(e.key) - 1];
      if (channel) void play([soundFor(channel, 0, 1)]);
    };
    window.addEventListener("keydown", test);
    return () => window.removeEventListener("keydown", test);
  }, [play]);

  return { blocked, play };
}
