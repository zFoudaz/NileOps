import React, { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Bot,
  History,
  Loader2,
  Maximize2,
  MessageCircle,
  Plus,
  Trash2,
  X,
} from 'lucide-react';
import { ChatComposer } from '@/components/chat/ChatComposer';
import { MarkdownMessage } from '@/components/chat/MarkdownMessage';
import { SOURCE_LABELS, useCustomerChat } from '@/hooks/useCustomerChat';

export const ChatWidget: React.FC = () => {
  const navigate = useNavigate();
  const [isOpen, setIsOpen] = useState(false);
  const [showHistory, setShowHistory] = useState(false);

  const {
    sessions,
    activeSessionId,
    messages,
    input,
    setInput,
    isLoadingHistory,
    isSending,
    streamingStatus,
    error,
    loadSessions,
    handleNewSession,
    handleSelectSession,
    handleDeleteSession,
    handleSend,
  } = useCustomerChat({ autoLoad: false });

  const messagesEndRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, isSending, isOpen]);

  const handleOpenWidget = () => {
    setIsOpen(true);
    void loadSessions(activeSessionId, false);
  };

  const onNewSession = () => {
    handleNewSession();
    setShowHistory(false);
  };

  const onSelectSession = async (sessionId: string) => {
    setShowHistory(false);
    await handleSelectSession(sessionId);
  };

  const onDeleteSession = async (e: React.MouseEvent, sessionId: string) => {
    e.stopPropagation();
    await handleDeleteSession(sessionId);
  };

  const onExpandToFullPage = () => {
    setIsOpen(false);
    setShowHistory(false);
    if (activeSessionId) {
      navigate(`/chat?session=${activeSessionId}`);
    } else {
      navigate('/chat?new=1');
    }
  };

  const onSubmit = () => {
    void handleSend(input);
  };

  return (
    <div className="fixed bottom-5 left-5 z-50" dir="rtl">
      {!isOpen ? (
        <button
          type="button"
          onClick={handleOpenWidget}
          aria-label="فتح مساعد بنك NileOps الذكي"
          className="flex items-center gap-2 rounded-full bg-[var(--teal)] text-white px-4 py-3 shadow-lg hover:bg-[var(--teal2)] transition-colors border border-[var(--gold)]/40"
        >
          <MessageCircle className="h-5 w-5 text-[var(--gold-light)]" />
          <span className="text-sm font-semibold">مساعد NileOps</span>
        </button>
      ) : (
        <div className="w-[360px] sm:w-[400px] h-[520px] max-h-[82vh] max-w-[calc(100vw-2rem)] flex flex-col rounded-2xl bg-[var(--card)] border border-[var(--line)] shadow-2xl overflow-hidden">
          {/* Header */}
          <div className="bg-[var(--teal)] text-white px-4 py-3 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <div className="h-8 w-8 rounded-full bg-white/15 flex items-center justify-center shrink-0">
                <Bot className="h-4 w-4 text-[var(--gold-light)]" />
              </div>
              <div className="min-w-0">
                <h2 className="text-sm font-bold leading-tight truncate">مساعد بنك NileOps</h2>
                <p className="text-[11px] text-white/80 truncate">السياسات والطلبات</p>
              </div>
            </div>

            <div className="flex items-center gap-1 shrink-0">
              <button
                type="button"
                onClick={onNewSession}
                title="محادثة جديدة"
                aria-label="محادثة جديدة"
                className="p-1.5 rounded-lg hover:bg-white/15 transition-colors"
              >
                <Plus className="h-4 w-4" />
              </button>
              <button
                type="button"
                onClick={() => setShowHistory((prev) => !prev)}
                title="المحادثات السابقة"
                aria-label="المحادثات السابقة"
                className={`p-1.5 rounded-lg transition-colors ${showHistory ? 'bg-white/25' : 'hover:bg-white/15'}`}
              >
                <History className="h-4 w-4" />
              </button>
              <button
                type="button"
                onClick={onExpandToFullPage}
                title="فتح في صفحة كاملة"
                aria-label="فتح في صفحة كاملة"
                className="p-1.5 rounded-lg hover:bg-white/15 transition-colors"
              >
                <Maximize2 className="h-4 w-4" />
              </button>
              <button
                type="button"
                onClick={() => setIsOpen(false)}
                title="إغلاق"
                aria-label="إغلاق"
                className="p-1.5 rounded-lg hover:bg-white/15 transition-colors"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
          </div>

          {/* Body */}
          {showHistory ? (
            <div className="flex-1 overflow-y-auto p-3 bg-[var(--bg)] space-y-2">
              <div className="flex items-center justify-between px-1 pb-1">
                <span className="text-xs font-semibold text-[var(--mut)]">المحادثات السابقة</span>
                <button
                  type="button"
                  onClick={onNewSession}
                  className="text-xs font-semibold text-[var(--teal)] hover:underline"
                >
                  + محادثة جديدة
                </button>
              </div>
              {sessions.length === 0 ? (
                <p className="text-xs text-[var(--mut)] text-center py-8">لا توجد محادثات سابقة بعد.</p>
              ) : (
                sessions.map((session) => (
                  <div
                    key={session.id}
                    onClick={() => void onSelectSession(session.id)}
                    role="button"
                    tabIndex={0}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        void onSelectSession(session.id);
                      }
                    }}
                    className={`flex items-center justify-between gap-2 p-2.5 rounded-xl border cursor-pointer transition-colors ${
                      session.id === activeSessionId
                        ? 'bg-[var(--in-bg)] border-[var(--teal)]/40'
                        : 'bg-[var(--card)] border-[var(--line)] hover:bg-[var(--hover-row)]'
                    }`}
                  >
                    <span className="text-xs font-medium text-[var(--ink)] truncate flex-1">
                      {session.title}
                    </span>
                    <button
                      type="button"
                      onClick={(e) => void onDeleteSession(e, session.id)}
                      aria-label="حذف المحادثة"
                      className="p-1 rounded hover:bg-[var(--bad-bg)] text-[var(--mut)] hover:text-[var(--bad)] transition-colors shrink-0"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))
              )}
            </div>
          ) : (
            <div className="flex-1 overflow-y-auto p-3.5 bg-[var(--bg)] space-y-3">
              {isLoadingHistory ? (
                <div className="flex items-center justify-center py-10 text-[var(--mut)] gap-2">
                  <Loader2 className="h-4 w-4 animate-spin" />
                  <span className="text-xs">جاري التحميل...</span>
                </div>
              ) : messages.length === 0 ? (
                <div className="bg-[var(--card)] border border-[var(--line)] rounded-2xl p-3.5 text-xs leading-relaxed text-[var(--ink)]">
                  مرحباً بك في مساعد بنك NileOps الذكي. يمكنك سؤالي عن منتجات وسياسات البنك أو متابعة طلباتك وحساباتك.
                </div>
              ) : (
                messages.map((msg) => {
                  const isUser = msg.role === 'user';
                  return (
                    <div
                      key={msg.id}
                      className={`flex flex-col ${isUser ? 'items-start' : 'items-end'}`}
                    >
                      <div
                        className={`max-w-[88%] rounded-2xl px-3.5 py-2.5 text-[13px] leading-relaxed break-words ${
                          isUser
                            ? 'bg-[var(--teal)] text-white rounded-br-sm whitespace-pre-wrap'
                            : 'bg-[var(--card)] text-[var(--ink)] border border-[var(--line)] rounded-bl-sm'
                        }`}
                      >
                        {isUser ? msg.content : <MarkdownMessage content={msg.content} />}
                      </div>

                      {!isUser && msg.sources && msg.sources.length > 0 && (
                        <div className="flex flex-wrap gap-1 mt-1 max-w-[86%]">
                          {msg.sources.map((src) => (
                            <span
                              key={src}
                              className="text-[10px] px-2 py-0.5 rounded-full bg-[var(--in-bg)] text-[var(--teal2)] border border-[var(--teal)]/15"
                            >
                              {SOURCE_LABELS[src] || src}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })
              )}

              {isSending && !messages.some((m) => m.id.startsWith('temp-assistant-')) && (
                <div className="flex justify-end">
                  <div className="bg-[var(--card)] border border-[var(--line)] rounded-2xl rounded-bl-sm px-3.5 py-2.5 flex items-center gap-2 text-xs text-[var(--mut)]">
                    <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--teal)]" />
                    <span>{streamingStatus || 'جاري البحث وإعداد الرد...'}</span>
                  </div>
                </div>
              )}

              {error && (
                <div className="bg-[var(--bad-bg)] text-[var(--bad)] border border-[var(--bad)]/20 rounded-xl px-3 py-2 text-xs">
                  {error}
                </div>
              )}

              <div ref={messagesEndRef} />
            </div>
          )}

          {/* Composer */}
          {!showHistory && (
            <div className="p-2.5 bg-[var(--card)] border-t border-[var(--line)]">
              <ChatComposer
                value={input}
                onChange={setInput}
                onSubmit={onSubmit}
                disabled={isSending}
                maxHeight={120}
                compact
              />
            </div>
          )}
        </div>
      )}
    </div>
  );
};
