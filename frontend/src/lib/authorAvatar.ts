const AVATAR_COLOR_CLASSES = [
  'bg-slate-200 text-slate-700',
  'bg-sky-100 text-sky-800',
  'bg-indigo-100 text-indigo-800',
  'bg-teal-100 text-teal-800',
  'bg-emerald-100 text-emerald-800',
  'bg-amber-100 text-amber-800',
  'bg-rose-100 text-rose-800',
  'bg-violet-100 text-violet-800',
] as const;

export function getAuthorInitial(author: string): string {
  const cleaned = author.trim().replace(/^@+/, '');
  const chars = Array.from(cleaned);
  if (chars.length === 0) {
    return '?';
  }
  return chars[0].toUpperCase();
}

export function getAuthorAvatarColorClass(seed: string): string {
  const normalized = seed.trim();
  if (!normalized) {
    return AVATAR_COLOR_CLASSES[0];
  }
  let hash = 0;
  for (let i = 0; i < normalized.length; i += 1) {
    hash = (hash * 31 + normalized.charCodeAt(i)) >>> 0;
  }
  return AVATAR_COLOR_CLASSES[hash % AVATAR_COLOR_CLASSES.length];
}
