import React, { useEffect, useRef } from 'react';
import { Send } from 'lucide-react';

interface ChatComposerProps {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  disabled?: boolean;
  maxHeight?: number;
  compact?: boolean;
  placeholder?: string;
}

export const ChatComposer: React.FC<ChatComposerProps> = ({
  value,
  onChange,
  onSubmit,
  disabled = false,
  maxHeight = 140,
  compact = false,
  placeholder = 'اكتب سؤالك هنا...',
}) => {
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    const nextHeight = Math.min(el.scrollHeight, maxHeight);
    el.style.height = `${nextHeight}px`;
    el.style.overflowY = el.scrollHeight > maxHeight ? 'auto' : 'hidden';
  }, [value, maxHeight]);

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      onSubmit();
    }
  };

  return (
    <div className={`flex items-end ${compact ? 'gap-2' : 'gap-2.5'}`}>
      <textarea
        ref={textareaRef}
        rows={1}
        dir="auto"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={handleKeyDown}
        placeholder={placeholder}
        disabled={disabled}
        className={`flex-1 resize-none rounded-xl border border-[var(--input-border)] bg-[var(--bg)] leading-relaxed text-[var(--ink)] placeholder:text-[var(--mut)] placeholder:text-right focus:outline-none focus:border-[var(--teal)] ${
          compact ? 'px-3 py-2 text-xs' : 'px-3.5 py-2.5 text-sm'
        }`}
      />
      <button
        type="button"
        onClick={onSubmit}
        disabled={!value.trim() || disabled}
        aria-label="إرسال"
        className={`rounded-xl bg-[var(--teal)] text-white flex items-center justify-center hover:bg-[var(--teal2)] disabled:opacity-45 disabled:cursor-not-allowed transition-colors shrink-0 ${
          compact ? 'h-9 w-9' : 'h-11 w-11'
        }`}
      >
        <Send className="h-4 w-4" />
      </button>
    </div>
  );
};
