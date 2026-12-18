import Dexie from 'dexie';
import type { AccountInfo } from '@/stores/accounts';
import { createAccount } from 'genlayer-js';

interface Accounts {
  accounts: AccountInfo[];
  selected: AccountInfo | null;
}

interface EncryptedAccounts {
  key: CryptoKey;
  iv: Uint8Array<ArrayBuffer>;
  ciphertext: ArrayBuffer;
}

// Protect against plaintext storage exports. Active scripts on this origin can
// still use the browser key, so this is not a substitute for a hardware wallet.
const db = new Dexie('studio-local-accounts');
db.version(1).stores({ vault: '' });
const vault = db.table<EncryptedAccounts, string>('vault');
let initial: Accounts | undefined;
let ready = false;
let pending = Promise.resolve();

export async function encryptAccounts(
  json: string,
): Promise<EncryptedAccounts> {
  const key = await crypto.subtle.generateKey(
    { name: 'AES-GCM', length: 256 },
    false,
    ['encrypt', 'decrypt'],
  );
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ciphertext = await crypto.subtle.encrypt(
    { name: 'AES-GCM', iv },
    key,
    new TextEncoder().encode(json),
  );
  return { key, iv, ciphertext };
}

export async function decryptAccounts({
  key,
  iv,
  ciphertext,
}: EncryptedAccounts): Promise<Accounts> {
  const bytes = await crypto.subtle.decrypt(
    { name: 'AES-GCM', iv },
    key,
    ciphertext,
  );
  return JSON.parse(new TextDecoder().decode(bytes));
}

export async function openAccountVault() {
  const record = await vault.get('accounts');
  if (record) {
    initial = await decryptAccounts(record);
  } else {
    const accounts: AccountInfo[] = JSON.parse(
      localStorage.getItem('accountsStore.accounts') || '[]',
    );
    const selected: AccountInfo | null = JSON.parse(
      localStorage.getItem('accountsStore.currentAccount') || 'null',
    );
    const oldKeys =
      localStorage.getItem('accountsStore.privateKeys')?.split(',') ?? [];
    const current = localStorage.getItem('accountsStore.currentPrivateKey');
    if (current) oldKeys.push(current);
    for (const key of oldKeys) {
      const privateKey = key as `0x${string}`;
      const { address } = createAccount(privateKey);
      if (!accounts.some((a) => a.privateKey === privateKey)) {
        accounts.push({ type: 'local', address, privateKey });
      }
    }
    if (
      selected?.privateKey &&
      !accounts.some((a) => a.privateKey === selected.privateKey)
    )
      accounts.push(selected);
    if (accounts.length > 0) {
      const json = JSON.stringify({ accounts, selected });
      await vault.add(await encryptAccounts(json), 'accounts');
      const saved = await vault.get('accounts');
      if (!saved) throw new Error('Could not verify account migration');
      initial = await decryptAccounts(saved);
      if (JSON.stringify(initial) !== json)
        throw new Error('Account migration mismatch');
      for (const name of [
        'accounts',
        'currentAccount',
        'privateKeys',
        'currentPrivateKey',
      ]) {
        localStorage.removeItem('accountsStore.' + name);
      }
    }
  }
  ready = true;
}

export function initialAccounts() {
  return initial;
}

export function saveAccounts(
  accounts: AccountInfo[],
  selected: AccountInfo | null,
) {
  if (!ready) return;
  const json = JSON.stringify({ accounts, selected });
  const write = pending.then(async () => {
    await vault.put(await encryptAccounts(json), 'accounts');
  });
  pending = write.catch(() => {
    window.alert(
      'Studio could not save your local accounts. Back up your keys before leaving.',
    );
  });
  return pending;
}
