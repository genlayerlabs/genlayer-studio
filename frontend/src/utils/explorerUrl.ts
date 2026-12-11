import { getRuntimeConfig } from './runtimeConfig';
import { useNetworkStore } from '@/stores/network';

// GenLayer explorers for the testnets. The genlayer-js presets point
// `blockExplorers` at the rollup chain explorer (scan.testnet-chain), which
// indexes rollup transactions only: it returns 404 for GenLayer transaction
// hashes. Both testnets run the same explorer app with the same routes.
const GENLAYER_EXPLORERS: Record<string, string> = {
  testnetBradbury: 'https://scan.bradbury.genlayer.com',
  testnetClarke: 'https://scan.clarke.genlayer.com',
};

/**
 * Get the explorer base URL for the currently selected network.
 *
 * Priority:
 * 1. VITE_EXPLORER_URL env var (explicit override).
 * 2. Testnets with a GenLayer explorer (Bradbury → https://scan.bradbury.genlayer.com,
 *    Clarke → https://scan.clarke.genlayer.com).
 * 3. Other non-Studio networks: the chain's own `blockExplorers.default.url`.
 * 4. Studio networks: derived from the current hostname
 *    (studio.genlayer.com → explorer-studio.genlayer.com, etc.).
 * 5. Fallback: http://localhost:3001
 */
export function getExplorerUrl(): string {
  const explicit = getRuntimeConfig('VITE_EXPLORER_URL');
  if (explicit) return explicit;

  // Chain-aware lookup when the network store is available (runtime).
  try {
    const networkStore = useNetworkStore();
    if (!networkStore.isStudio) {
      const genlayerExplorer = GENLAYER_EXPLORERS[networkStore.currentNetwork];
      if (genlayerExplorer) return genlayerExplorer;
      const chainExplorer =
        networkStore.chain.blockExplorers?.default?.url ?? '';
      if (chainExplorer) return chainExplorer.replace(/\/$/, '');
    }
  } catch {
    // Pinia not yet initialized (e.g. very early boot) — fall through to
    // the hostname-based heuristic.
  }

  const host = window.location.hostname;
  if (host.endsWith('.genlayer.com')) {
    return `https://explorer-${host.replace('.genlayer.com', '')}.genlayer.com`;
  }

  return 'http://localhost:3001';
}
