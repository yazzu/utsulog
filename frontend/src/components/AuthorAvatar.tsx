import { useEffect, useState } from 'react';
import { getAuthorAvatarColorClass, getAuthorInitial } from '../lib/authorAvatar';

interface AuthorAvatarProps {
  author: string;
  authorChannelId?: string;
  authorIconUrl?: string;
}

export default function AuthorAvatar({
  author,
  authorChannelId,
  authorIconUrl,
}: AuthorAvatarProps) {
  const [imageFailed, setImageFailed] = useState(false);

  useEffect(() => {
    setImageFailed(false);
  }, [authorIconUrl]);

  if (authorIconUrl && !imageFailed) {
    return (
      <img
        src={authorIconUrl}
        onError={() => setImageFailed(true)}
        alt={`${author} Avatar`}
        className="w-10 h-10 rounded-full object-cover shrink-0"
      />
    );
  }

  const initial = getAuthorInitial(author);
  const colorClass = getAuthorAvatarColorClass(authorChannelId || author);

  return (
    <div
      role="img"
      aria-label={`${author} Avatar`}
      className={`w-10 h-10 rounded-full shrink-0 flex items-center justify-center font-semibold text-sm select-none ${colorClass}`}
    >
      {initial}
    </div>
  );
}
