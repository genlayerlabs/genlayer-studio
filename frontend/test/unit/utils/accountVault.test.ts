// @vitest-environment node
import { describe, it, expect, vi, afterEach } from 'vitest';

const store = vi.hoisted(() => ({
  get: vi.fn(),
  add: vi.fn(),
  put: vi.fn(),
}));

vi.mock('dexie', () => ({
  default: class {
    version() {
      return { stores: () => {} };
    }
    table() {
      return store;
    }
  },
}));

import {
  openAccountVault,
  initialAccounts,
  encryptAccounts,
  decryptAccounts,
} from '@/utils/accountVault';

describe('local account protection', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.resetAllMocks();
  });

  it('uses an authenticated, non-extractable key and detects tampering', async () => {
    const json = JSON.stringify({ accounts: [], selected: null });
    const entry = await encryptAccounts(json);
    expect(entry.key.extractable).toBe(false);
    expect(await decryptAccounts(entry)).toEqual(JSON.parse(json));
    await expect(crypto.subtle.exportKey('raw', entry.key)).rejects.toThrow();
    new Uint8Array(entry.ciphertext)[0] ^= 1;
    await expect(decryptAccounts(entry)).rejects.toThrow();
  });

  it('keeps the previous copy until it can read back the encrypted accounts', async () => {
    const accounts = [
      { type: 'local', address: '0x01', privateKey: 'fixture' },
    ];
    const storage = {
      getItem: (k: string) =>
        k === 'accountsStore.accounts' ? JSON.stringify(accounts) : null,
      removeItem: vi.fn(),
    };
    vi.stubGlobal('localStorage', storage);
    store.add.mockRejectedValueOnce(new Error('storage full'));
    await expect(openAccountVault()).rejects.toThrow('storage full');
    expect(storage.removeItem).not.toHaveBeenCalled();
    store.add.mockImplementationOnce(async (record) => {
      store.get.mockResolvedValueOnce(structuredClone(record));
    });
    await openAccountVault();
    expect(initialAccounts()?.accounts).toEqual(accounts);
    expect(storage.removeItem).toHaveBeenCalledWith('accountsStore.accounts');
  });
});
