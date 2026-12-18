import { expect, it, vi } from 'vitest';
import { studioSignaturePrefix } from '@/utils/studioSignatures';

vi.mock('@/utils/runtimeConfig', () => ({
  getRuntimeConfig: () => 'studio.example',
}));

it('uses the same domain encoding as the Studio backend', () => {
  const prefix = studioSignaturePrefix(61999, 'upgrade');
  expect(new TextDecoder().decode(prefix)).toBe(
    'GenLayer Studio v1:61999:studio.example:upgrade:',
  );
  expect(studioSignaturePrefix(61999, 'cancel')).not.toEqual(prefix);
  expect(studioSignaturePrefix(61899, 'upgrade')).not.toEqual(prefix);
});
