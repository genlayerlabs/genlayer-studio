import { stringToBytes } from 'viem';
import { getRuntimeConfig } from './runtimeConfig';

export function studioSignaturePrefix(
  chainId: number,
  action: 'upgrade' | 'cancel',
) {
  const domain = getRuntimeConfig('VITE_STUDIO_SIGNING_DOMAIN');
  return stringToBytes(
    domain ? `GenLayer Studio v1:${chainId}:${domain}:${action}:` : '',
  );
}
