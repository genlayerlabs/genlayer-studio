/**
 * Switching the network must drop the cached contract-schema result.
 *
 * The schema query key is ['schema', contractId] and has no network in it. A
 * schema request that failed on one network (e.g. a CORS error on Bradbury)
 * stays cached after the user switches to another network on the same
 * contract, so the "Could not load contract schema" error persists even though
 * the new network's RPC would answer.
 */
import { describe, it, expect, vi } from 'vitest';
import { nextTick } from 'vue';

const h = vi.hoisted(() => ({
  invalidateQueries: vi.fn(),
  networkStore: {
    isStudio: false,
    rpcUrl: 'https://rpc.bradbury.genlayer.com',
    chain: {},
  } as { isStudio: boolean; rpcUrl: string; chain: object },
}));

vi.mock('vue', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue')>();
  h.networkStore = actual.reactive(h.networkStore);
  return actual;
});

vi.mock('@/stores', () => ({
  useContractsStore: vi.fn(() => ({
    currentContract: { id: 'c1', name: 'T', content: 'class Foo: pass' },
    deployedContracts: [],
  })),
  useTransactionsStore: vi.fn(() => ({ transactions: [] })),
  useAccountsStore: vi.fn(() => ({ selectedAccount: { address: '0xU' } })),
}));

vi.mock('@/hooks', () => ({
  useEventTracking: vi.fn(() => ({ trackEvent: vi.fn() })),
  useGenlayer: vi.fn(() => ({
    client: { value: {} },
    transactionClient: { value: {} },
  })),
  useRpcClient: vi.fn(() => ({})),
  useWallet: vi.fn(() => ({ walletProvider: { value: undefined } })),
  useChainEnforcer: vi.fn(() => ({ ensureCorrectChain: vi.fn() })),
}));

vi.mock('@/stores/network', () => ({
  useNetworkStore: vi.fn(() => h.networkStore),
}));

vi.mock('@/hooks/useMockContractData', () => ({
  useMockContractData: vi.fn(() => ({
    mockContractId: 'm',
    mockContractSchema: {},
  })),
}));

vi.mock('@kyvg/vue3-notification', () => ({ notify: vi.fn() }));

vi.mock('@tanstack/vue-query', () => ({
  useQuery: vi.fn(() => ({
    data: { value: null },
    isLoading: { value: false },
    refetch: vi.fn(),
  })),
  useQueryClient: vi.fn(() => ({ invalidateQueries: h.invalidateQueries })),
}));

vi.mock('@vueuse/core', () => ({
  useDebounceFn: vi.fn((fn: () => unknown) => fn),
}));

describe('useContractQueries — network switch', () => {
  it('invalidates the schema query when the RPC URL changes', async () => {
    const { useContractQueries } = await import('@/hooks/useContractQueries');
    useContractQueries();
    h.invalidateQueries.mockClear();

    h.networkStore.rpcUrl = 'https://rpc.clarke.genlayer.com';
    await nextTick();

    expect(h.invalidateQueries).toHaveBeenCalledWith({
      queryKey: ['schema', 'c1'],
    });
  });
});
