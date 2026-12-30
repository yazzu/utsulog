import { describe, expect, it } from 'vitest';
import { getAuthorAvatarColorClass, getAuthorInitial } from './authorAvatar';

describe('getAuthorInitial', () => {
  it('returns first character uppercased', () => {
    expect(getAuthorInitial('alice')).toBe('A');
    expect(getAuthorInitial('みひろ')).toBe('み');
  });

  it('strips leading @ from handles', () => {
    expect(getAuthorInitial('@Utsuro_himuro')).toBe('U');
    expect(getAuthorInitial('  @test_user')).toBe('T');
  });

  it('handles surrogate pair emojis without splitting code units', () => {
    expect(getAuthorInitial('❄うつろ')).toBe('❄');
    expect(getAuthorInitial('😀ファン')).toBe('😀');
  });

  it('falls back to ? for empty names', () => {
    expect(getAuthorInitial('')).toBe('?');
    expect(getAuthorInitial('   ')).toBe('?');
    expect(getAuthorInitial('@@@')).toBe('?');
  });
});

describe('getAuthorAvatarColorClass', () => {
  it('returns deterministic color class for the same seed', () => {
    const first = getAuthorAvatarColorClass('UC12345');
    const second = getAuthorAvatarColorClass('UC12345');
    expect(first).toBe(second);
    expect(first).toContain('bg-');
    expect(first).toContain('text-');
  });

  it('returns default color class for empty seed', () => {
    expect(getAuthorAvatarColorClass('')).toBe('bg-slate-200 text-slate-700');
  });
});
