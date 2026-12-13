/** Decode the payload of an OSC 52 clipboard-set sequence. */
const MAX_CLIPBOARD_BYTES = 1024 * 1024

export function decodeOsc52(data: string): string | null {
  const separator = data.indexOf(';')
  if (separator < 0) return null
  const target = data.slice(0, separator)
  // c is the clipboard; selection prefixes occur on some terminal emulators.
  if (target !== 'c' && !/^[0-9]+c$/.test(target)) return null
  const encoded = data.slice(separator + 1)
  if (!encoded || encoded.startsWith('?') || encoded.length > MAX_CLIPBOARD_BYTES * 2) return null
  // Buffer's base64 decoder is permissive; reject malformed input first.
  if (!/^[A-Za-z0-9+/]*={0,2}$/.test(encoded) || encoded.length % 4 !== 0) return null
  try {
    const bytes = Uint8Array.from(atob(encoded), (c) => c.charCodeAt(0))
    if (!bytes.length || bytes.length > MAX_CLIPBOARD_BYTES) return null
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes)
  } catch {
    return null
  }
}
