import { beforeEach, describe, expect, it, vi } from 'vitest';

const store = vi.hoisted(() => ({
  isStudio: false,
  currentNetwork: 'testnetBradbury',
  chain: {
    blockExplorers: {
      default: { url: 'https://scan.testnet-chain.genlayer.com/' },
    },
  },
}));

vi.mock('@/stores/network', () => ({ useNetworkStore: () => store }));
vi.mock('@/utils/runtimeConfig', () => ({ getRuntimeConfig: () => '' }));

import { getExplorerUrl } from '@/utils/explorerUrl';

describe('getExplorerUrl', () => {
  beforeEach(() => {
    store.isStudio = false;
  });

  it('links Bradbury to the Bradbury GenLayer explorer', () => {
    store.currentNetwork = 'testnetBradbury';
    expect(getExplorerUrl()).toBe('https://scan.bradbury.genlayer.com');
  });

  it('links Clarke to the Clarke GenLayer explorer', () => {
    store.currentNetwork = 'testnetClarke';
    expect(getExplorerUrl()).toBe('https://scan.clarke.genlayer.com');
  });

  it('falls back to the chain explorer for other non-Studio networks', () => {
    store.currentNetwork = 'testnetAsimov';
    expect(getExplorerUrl()).toBe('https://scan.testnet-chain.genlayer.com');
  });
});
