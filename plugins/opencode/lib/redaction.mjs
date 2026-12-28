import { isIP } from "node:net";

const MAX_NODES = 2000;
const MAX_DEPTH = 16;
const MAX_STRING = 10000;
const REDACTION_OVERLAP = 4096;
const PHONE_FIELD_PREFIX = '"phone":"';
const NUMERIC_FIELD_PREFIXES = new Map([
  ["port", '"ports":"'], ["ports", '"ports":"'],
  ["phone", PHONE_FIELD_PREFIX], ["tel", PHONE_FIELD_PREFIX], ["电话", PHONE_FIELD_PREFIX],
]);
function isSecretKey(key) {
  const segments = String(key).replace(/([a-z0-9])([A-Z])/g, "$1_$2").toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  const joined = segments.join("");
  if (["authorization", "cookie"].some((suffix) => joined.endsWith(suffix))) return true;
  if (segments.some((segment, index) => ["authorization", "cookie"].includes(segment) && ["header", "value", "credential"].includes(segments[index + 1]))) return true;
  if (["apikey", "password", "passwordhash", "passwd", "pwd", "secret", "token", "credential", "credentials", "privatekey"].some((suffix) => joined.endsWith(suffix))) return true;
  if (segments.some((segment) => ["password", "passwd", "pwd", "secret", "token"].includes(segment))) return true;
  return segments.some((segment, index) => segment === "api" && segments[index + 1] === "key");
}
const RULES = [
  [/-----BEGIN [^-\r\n]*PRIVATE KEY-----[\s\S]*?-----END [^-\r\n]*PRIVATE KEY-----/g, "[REDACTED_PRIVATE_KEY]"],
  [/\b(?:password|passwd|pwd|secret|token|api[_-]?key)\s*[:=]\s*(?:["'][^"']*["']|[^\s,;]+)/gi, "[REDACTED_SECRET]"],
  [/(--(?:api[-_]?key|password|secret|token)\s+)(?:["'][^"']*["']|[^\s,;]+)/gi, "$1[REDACTED]"],
  [/\bBearer\s+[A-Za-z0-9._~+/-]+=*/gi, "Bearer [REDACTED]"],
  [/\b(cookie|set-cookie|authorization)\s*[:=]\s*[^\r\n]+/gi, "$1=[REDACTED]"],
  [/\bAKIA[0-9A-Z]{16}\b/g, "[REDACTED_AWS_KEY]"],
  [/\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g, "[REDACTED_JWT]"],
  [/\b(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|glpat-|xox[baprs]-)[A-Za-z0-9_-]{12,}\b/g, "[REDACTED_TOKEN]"],
  [/\b[a-z][a-z0-9+.-]*:\/\/[^\s/@:]+:[^\s/@]+@[^\s]+/gi, "[REDACTED_CONNECTION_STRING]"],
  [/\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b/gi, "[REDACTED_EMAIL]"],
  [/(?<![\w])(?<!\d\.)\+\d(?:[ \t().-]*(?!(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-]))\d){15,}/g, "[REDACTED_NUMBER]"],
  [/(?<![\w])(?<!\d\.)\+\d(?:[ \t().-]*(?!(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-]))\d){6,}/g, "[REDACTED_PHONE]"],
  // The first group preserves only explicitly labeled, valid port ranges.
  [/(\\*"[Pp][Oo][Rr][Tt][Ss]?\\*"[ \t\r\n]*:[ \t\r\n]*\\*"(?:[ \t]|\\+t)*(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])-(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])(?![\w-])(?:(?:(?:[ \t]|\\+t)*,(?:[ \t]|\\+t)*|(?:[ \t]|\\+t)+)(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])-(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])(?![\w-]))*(?:[ \t]|\\+t)*\\*"|\b[Pp][Oo][Rr][Tt][Ss]?(?:[ \t]+[Rr][Aa][Nn][Gg][Ee][Ss]?)?(?:[ \t]*[:=][ \t]*|[ \t]+)(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])-(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])(?![\w-])(?:(?:[ \t]*,[ \t]*|[ \t]+)(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])-(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])(?![\w-]))*)|(?:\b(?!(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-]))(?!(?<=(?<![\w-])\d{4}-)(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-])|(?<=(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-)(?:0[1-9]|[12]\d|3[01])(?![\d-]))(?!1[3-9]\d{9}[ \t]*\([ \t]*\d+(?:[.,]\d+)?[ \t]*[A-Za-z\u3400-\u4DBF\u4E00-\u9FFF]+(?:[ \t]+[A-Za-z\u3400-\u4DBF\u4E00-\u9FFF]+)*[ \t]*\))\d(?:[ \t()-]*(?!(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-]))\d){12,}\b)/g, (_match, ports) => ports ?? "[REDACTED_NUMBER]"],
  [/(\\*"(?:[Pp][Hh][Oo][Nn][Ee]|[Tt][Ee][Ll]|\u7535\u8bdd|\\u7535\\u8bdd)\\*"[ \t\r\n]*:[ \t\r\n]*\\*"(?:[ \t]|\\+t)*)(?:\d{5}(?:(?:[ \t]|\\+t)|-)\d{5}|\d{7,12})(?=(?:[ \t]|\\+t)*\\*")/g, "$1[REDACTED_PHONE]"],
  // Reuse the field name quote escaping when replacing an integer with a string.
  [/((?<!\\)(\\*)"(?:[Pp][Hh][Oo][Nn][Ee]|[Tt][Ee][Ll]|\u7535\u8bdd|\\u7535\\u8bdd)\2"(?:[ \t\r\n]|\\+[nrt])*:(?:[ \t\r\n]|\\+[nrt])*)\d{7,12}(?=(?:[ \t\r\n]|\\+[nrt])*(?:[,;}\]]|$))/g, "$1$2\"[REDACTED_PHONE]$2\""],
  // Phone-label branch is a finite, documented enumeration (Phone/phone/PHONE, Tel:/TEL:/tel:/Tel bare forms, Tel./tel., full-width colon variants; colon optional, optional space after colon; labels must be standalone words - otel-style suffixes are not labels). CN numbers/area codes are the current scope; unlisted labels and overseas formats are out of scope. Labeled 7–12 digit or 5+5 grouped runs are treated as phones; >=13-digit runs fall back to the NUMBER rule.
  [/(\\*"[Pp][Oo][Rr][Tt][Ss]?\\*"[ \t\r\n]*:[ \t\r\n]*\\*"(?:[ \t]|\\+t)*(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])-(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])(?![\w-])(?:(?:(?:[ \t]|\\+t)*,(?:[ \t]|\\+t)*|(?:[ \t]|\\+t)+)(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])-(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])(?![\w-]))*(?:[ \t]|\\+t)*\\*"|\b[Pp][Oo][Rr][Tt][Ss]?(?:[ \t]+[Rr][Aa][Nn][Gg][Ee][Ss]?)?(?:[ \t]*[:=][ \t]*|[ \t]+)(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])-(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])(?![\w-])(?:(?:[ \t]*,[ \t]*|[ \t]+)(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])-(?:\d{1,4}|[0-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])(?![\w-]))*)|(?:(?<![\w])(?<!\d\.)(?!(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-]))(?!(?<=(?<![\w-])\d{4}-)(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-])|(?<=(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-)(?:0[1-9]|[12]\d|3[01])(?![\d-]))(?:(?:400|800)[ \t.-]?(?!(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-]))\d{3}[ \t.-]?(?!(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-]))\d{4}|1[3-9]\d{9}|\b04\d{2}[ \t-]\d{3}[ \t-]\d{3}(?!\w)|\b04\d{8}(?!\w)|\b\d{2}([ \t-]\d{2}){4}(?!\w)|\b\d{5}[ \t-]\d{6}(?!\w)|\b[6-9]\d{4}[ \t]\d{5}(?!\w)|\b(?:6553[6-9]|655[4-9]\d|65[6-9]\d{2}|6[6-9]\d{3}|[7-9]\d{4})[ \t-]\d{5}(?!\w)|\b\d{5}[ \t-](?:6553[6-9]|655[4-9]\d|65[6-9]\d{2}|6[6-9]\d{3}|[7-9]\d{4})(?!\w)|(?:(?<=\bPhone: |\bPHONE: |\bphone: )|(?<=\bPhone |\bPHONE |\bphone |\bPhone:|\bPHONE:|\bphone:)|(?<=\bTel: |\bTEL: |\btel: )|(?<=\bTel:|\bTEL:|\btel:|\bTel |\bTEL |\btel )|(?<=\bTel\.|\btel\.)|(?<=电话： |电话: )|(?<=电话：|电话:))\b(?:\d{5}[ \t-]\d{5}|\d{7,12})(?!\w)|(?:\(\d{2,4}\)[ \t.-]*|0\d{2,3}[ \t.-]+)\d{7,8}|\d{2,4}[ \t().-]+(?!(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-]))\d{3,4}[ \t().-]+(?!(?<![\w-])\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\d-]))\d{4})(?!\w))/g, (_match, ports) => ports ?? "[REDACTED_PHONE]"],
  [/(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,}(?:(?:\d{1,3}\.){3}\d{1,3}|[0-9A-Fa-f]{0,4})(?![\w:.])/g, (value) => isIP(value) === 6 ? "[REDACTED_IP]" : value],
  [/\b(?:\d{1,3}\.){3}\d{1,3}\b/g, "[REDACTED_IP]"],
];

export function redactString(value, maxLength = MAX_STRING, jsonDepth = 0, fieldName = "") {
  let output;
  try {
    const input = String(value);
    const oversized = input.length > maxLength + REDACTION_OVERLAP;
    const trimmed = (oversized ? input.slice(0, maxLength + REDACTION_OVERLAP) : input).trimStart();
    if (oversized && ["{", "[", '"'].includes(trimmed[0])) return "[TRUNCATED_JSON]";
    if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
      try {
        const parsed = JSON.parse(input);
        const serialized = JSON.stringify(redact(parsed));
        return serialized.slice(0, maxLength);
      }
      catch { /* Fall back to text redaction for non-JSON content. */ }
    }
    if (trimmed.startsWith('"')) {
      try {
        const decoded = JSON.parse(input);
        const nested = typeof decoded === "string" ? decoded.trimStart() : "";
        if (["{", "[", '"'].includes(nested[0])) {
          if (jsonDepth >= 4) return JSON.stringify("[REDACTED_NESTED_JSON]");
          return JSON.stringify(redactString(decoded, maxLength, jsonDepth + 1)).slice(0, maxLength);
        }
      }
      catch { /* Fall back to text redaction for non-JSON content. */ }
    }
    output = (input.length > maxLength ? input.slice(0, maxLength + REDACTION_OVERLAP) : input)
      .replace(/-----BEGIN [^-\r\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-\r\n]*PRIVATE KEY-----|$)/g, "[REDACTED_PRIVATE_KEY]");
  }
  catch { return "[UNSERIALIZABLE]"; }
  const prefix = NUMERIC_FIELD_PREFIXES.get(fieldName.toLowerCase());
  const fieldPrefix = prefix && /^[\d, \t-]+$/.test(output) ? prefix : "";
  if (fieldPrefix) output = `${fieldPrefix}${output}"`;
  for (const [pattern, replacement] of RULES) output = output.replace(pattern, replacement);
  if (fieldPrefix) output = output.slice(fieldPrefix.length, -1);
  output = output
    .replace(/\b[A-Z0-9._%+-]+@[A-Z0-9.-]*$/i, "[REDACTED_TRUNCATED]")
    .replace(/\b(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|glpat-|xox[baprs]-)[A-Za-z0-9_-]*$/i, "[REDACTED_TRUNCATED]");
  return output.slice(0, maxLength);
}

export function safeErrorMessage(error) {
  return redactString(error?.message || "unknown error", 1000);
}

export function redact(value, options = {}) {
  const state = options.state || { nodes: 0, seen: new WeakSet() };
  const depth = options.depth || 0;
  state.nodes += 1;
  if (state.nodes > (options.maxNodes || MAX_NODES)) return "[NODE_LIMIT]";
  if (depth > (options.maxDepth || MAX_DEPTH)) return "[DEPTH_LIMIT]";
  if (typeof value === "string") return redactString(value, MAX_STRING, 0, options.fieldName);
  if (Number.isInteger(value) && NUMERIC_FIELD_PREFIXES.get(options.fieldName?.toLowerCase()) === PHONE_FIELD_PREFIX) {
    const text = String(value);
    const cleaned = redactString(text, MAX_STRING, 0, options.fieldName);
    return cleaned === text ? value : cleaned;
  }
  if (typeof value === "bigint") return value.toString();
  if (["function", "symbol", "undefined"].includes(typeof value)) return undefined;
  if (Array.isArray(value)) {
    if (state.seen.has(value)) return "[REPEATED_REFERENCE]";
    state.seen.add(value);
    const result = [];
    for (const item of value) {
      if (state.nodes >= (options.maxNodes || MAX_NODES)) { result.push("[NODE_LIMIT]"); break; }
      result.push(redact(item, { ...options, state, depth: depth + 1, fieldName: "" }));
    }
    return result;
  }
  if (value && typeof value === "object") {
    if (state.seen.has(value)) return "[REPEATED_REFERENCE]";
    state.seen.add(value);
    const result = {};
    for (const key of Object.keys(value)) {
      if (state.nodes >= (options.maxNodes || MAX_NODES)) { result.__truncated__ = "[NODE_LIMIT]"; break; }
      const descriptor = Object.getOwnPropertyDescriptor(value, key);
      if (!descriptor) continue;
      if (!("value" in descriptor)) { result[key] = "[GETTER]"; continue; }
      const item = descriptor.value;
      const redacted = isSecretKey(key) ? "[REDACTED]" :
        redact(item, { ...options, state, depth: depth + 1, fieldName: key });
      if (redacted !== undefined) result[key] = redacted;
    }
    return result;
  }
  return value;
}
