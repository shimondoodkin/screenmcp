/** MCP content blocks returned from a tool call. */
export type ContentBlock =
  | { type: 'text'; text: string }
  | { type: 'image'; data: string; mimeType: string };

/** Guess the MIME type of base64 image data from its leading bytes. Devices send WebP. */
export function imageMimeType(b64: string): string {
  if (b64.startsWith('iVBORw0KGgo')) return 'image/png';
  if (b64.startsWith('/9j/')) return 'image/jpeg';
  return 'image/webp';
}

/**
 * Turn a device command result into MCP content blocks.
 *
 * A result carrying a base64 `image` (screenshot, camera, window/region
 * captures) becomes an MCP `image` block, so the client model actually sees
 * it, followed by a text block with the remaining fields. Everything else is
 * returned as pretty-printed JSON text.
 */
export function resultContent(result: unknown): ContentBlock[] {
  if (result && typeof result === 'object' && !Array.isArray(result)) {
    const { image, ...rest } = result as Record<string, unknown>;
    if (typeof image === 'string' && image.length > 0) {
      const blocks: ContentBlock[] = [{ type: 'image', data: image, mimeType: imageMimeType(image) }];
      if (Object.keys(rest).length > 0) {
        blocks.push({ type: 'text', text: JSON.stringify(rest, null, 2) });
      }
      return blocks;
    }
  }
  return [{ type: 'text', text: JSON.stringify(result ?? {}, null, 2) }];
}
