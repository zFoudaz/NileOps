import React, { useState, useRef } from 'react';
import { createPortal } from 'react-dom';
import { Lock } from 'lucide-react';
import type { ReviewLock } from '@/types';
import { cn } from '@/lib/utils';

interface LockIndicatorProps {
  reviewLock: ReviewLock;
}

export const LockIndicator: React.FC<LockIndicatorProps> = ({ reviewLock }) => {
  const triggerRef = useRef<HTMLSpanElement | null>(null);
  const [tooltipPos, setTooltipPos] = useState<{ top: number; left: number } | null>(null);

  const label = reviewLock.is_mine
    ? `قيد المراجعة بواسطة ${reviewLock.employee_name} (أنت)`
    : `قيد المراجعة بواسطة ${reviewLock.employee_name}`;

  const showTooltip = () => {
    if (!triggerRef.current) return;
    const rect = triggerRef.current.getBoundingClientRect();
    setTooltipPos({
      top: rect.top - 8,
      left: rect.left + rect.width / 2,
    });
  };

  const hideTooltip = () => {
    setTooltipPos(null);
  };

  return (
    <>
      <span
        ref={triggerRef}
        tabIndex={0}
        aria-label={label}
        onMouseEnter={showTooltip}
        onMouseLeave={hideTooltip}
        onFocus={showTooltip}
        onBlur={hideTooltip}
        onClick={(e) => e.stopPropagation()}
        className={cn(
          'h-8 w-8 rounded-full inline-flex items-center justify-center transition-transform hover:scale-105 cursor-default focus:outline-none',
          reviewLock.is_mine
            ? 'bg-[var(--in-bg)] text-[var(--teal)] border border-[var(--teal)]/35'
            : 'bg-[var(--warn-bg)] text-[var(--warn)] border border-[var(--warn)]/35'
        )}
      >
        <Lock className="h-4 w-4" aria-hidden="true" />
      </span>

      {tooltipPos &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            role="tooltip"
            style={{ top: tooltipPos.top, left: tooltipPos.left }}
            className="fixed -translate-x-1/2 -translate-y-full bg-[#0f2b2a] text-white text-[12px] font-medium px-2.5 py-1.5 rounded-[8px] shadow-md whitespace-nowrap pointer-events-none z-50"
          >
            {label}
            <span
              aria-hidden="true"
              className="absolute left-1/2 top-full -translate-x-1/2 border-4 border-transparent border-t-[#0f2b2a]"
            />
          </div>,
          document.body
        )}
    </>
  );
};
