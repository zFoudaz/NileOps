import React, { useEffect, useState } from 'react';
import { Loader2 } from 'lucide-react';
import api from '@/lib/api';
import { cn } from '@/lib/utils';

function isDirectBrowserUrl(src: string): boolean {
  return src.startsWith('blob:') || src.startsWith('data:');
}

function toApiRequestUrl(src: string): string {
  if (src.startsWith('http://') || src.startsWith('https://')) {
    return src;
  }
  const normalized = src.replace(/\\/g, '/');
  const withLeadingSlash = normalized.startsWith('/') ? normalized : `/${normalized}`;
  if (withLeadingSlash.startsWith('/api/')) {
    return withLeadingSlash.slice(4);
  }
  return withLeadingSlash;
}

export interface UseAuthenticatedImageResult {
  objectUrl: string | null;
  isLoading: boolean;
  hasError: boolean;
}

export function useAuthenticatedImage(src?: string | null): UseAuthenticatedImageResult {
  const [state, setState] = useState<UseAuthenticatedImageResult>(() => ({
    objectUrl: src && isDirectBrowserUrl(src) ? src : null,
    isLoading: Boolean(src && !isDirectBrowserUrl(src)),
    hasError: false,
  }));

  useEffect(() => {
    if (!src) {
      setState({ objectUrl: null, isLoading: false, hasError: false });
      return;
    }

    if (isDirectBrowserUrl(src)) {
      setState({ objectUrl: src, isLoading: false, hasError: false });
      return;
    }

    let cancelled = false;
    let createdUrl: string | null = null;
    const controller = new AbortController();

    setState({ objectUrl: null, isLoading: true, hasError: false });

    api
      .get<Blob>(toApiRequestUrl(src), {
        responseType: 'blob',
        signal: controller.signal,
      })
      .then((response) => {
        if (cancelled) return;
        createdUrl = URL.createObjectURL(response.data);
        setState({ objectUrl: createdUrl, isLoading: false, hasError: false });
      })
      .catch(() => {
        if (cancelled || controller.signal.aborted) return;
        setState({ objectUrl: null, isLoading: false, hasError: true });
      });

    return () => {
      cancelled = true;
      controller.abort();
      if (createdUrl) {
        URL.revokeObjectURL(createdUrl);
      }
    };
  }, [src]);

  return state;
}

export interface AuthenticatedImageProps
  extends Omit<React.ImgHTMLAttributes<HTMLImageElement>, 'src'> {
  src?: string | null;
}

export const AuthenticatedImage: React.FC<AuthenticatedImageProps> = ({
  src,
  alt,
  className,
  onError,
  ...rest
}) => {
  const { objectUrl, isLoading, hasError } = useAuthenticatedImage(src);

  useEffect(() => {
    if (hasError && onError) {
      onError({} as React.SyntheticEvent<HTMLImageElement, Event>);
    }
  }, [hasError, onError]);

  if (!src || hasError) {
    return null;
  }

  if (isLoading || !objectUrl) {
    return (
      <div
        className={cn(
          'flex items-center justify-center bg-[var(--bg)]/50 text-[var(--mut)]',
          className
        )}
        aria-label={alt || 'جاري تحميل الصورة'}
      >
        <Loader2 className="h-5 w-5 animate-spin" />
      </div>
    );
  }

  return (
    <img
      src={objectUrl}
      alt={alt}
      className={className}
      onError={onError}
      {...rest}
    />
  );
};
