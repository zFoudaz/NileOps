import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { ArrowRight, Bot, History, Loader2, Plus, Trash2, X } from 'lucide-react';
import { ChatComposer } from '@/components/chat/ChatComposer';
import { MarkdownMessage } from '@/components/chat/MarkdownMessage';
import { SOURCE_LABELS, useCustomerChat } from '@/hooks/useCustomerChat';

export const ChatPage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);

  const [initialSessionParam] = useState(() => searchParams.get('session'));
  const [startFreshParam] = useState(() => searchParams.get('new') === '1');

  const handleSessionActivated = useCallback(
    (sessionId: string | null) => {
      if (sessionId) {
        setSearchParams({ session: sessionId }, { replace: true });
      } else {
        setSearchParams({}, { replace: true });
      }
    },
    [setSearchParams]
  );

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
    handleNewSession,
    handleSelectSession,
    handleDeleteSession,
    handleSend,
  } = useCustomerChat({
    initialSessionId: initialSessionParam,
    startFresh: startFreshParam,
    autoLoad: true,
    onSessionActivated: handleSessionActivated,
  });

  const messagesEndRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, isSending]);

  const onStartNewChat = () => {
    handleNewSession();
    setMobileSidebarOpen(false);
  };

  const onPickSession = async (sessionId: string) => {
    setMobileSidebarOpen(false);
    await handleSelectSession(sessionId);
  };

  const onRemoveSession = async (e: React.MouseEvent, sessionId: string) => {
    e.stopPropagation();
    await handleDeleteSession(sessionId);
  };

  const submitMessage = () => {
    void handleSend(input);
  };

  const activeSession = sessions.find((s) => s.id === activeSessionId);

  return (
    <div
      className="relative flex h-[calc(100vh-145px)] min-h-[540px] rounded-2xl bg-[var(--card)] border border-[var(--line)] shadow-sm overflow-hidden"
      dir="rtl"
    >
      {/* Mobile Sidebar Backdrop */}
      {mobileSidebarOpen && (
        <div
          className="fixed inset-0 z-30 bg-black/30 md:hidden"
          onClick={() => setMobileSidebarOpen(false)}
          aria-hidden="true"
        />
      )}

      {/* Right Sidebar: Conversation History (first child in RTL renders on the right) */}
      <aside
        className={`${
          mobileSidebarOpen ? 'translate-x-0' : 'translate-x-full md:translate-x-0'
        } fixed md:static inset-y-0 right-0 z-40 w-72 lg:w-80 bg-[var(--bg)] border-e border-[var(--line)] flex flex-col transition-transform duration-200 md:shrink-0`}
      >
        <div className="px-4 py-3.5 border-b border-[var(--line)] bg-[var(--card)] flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <History className="h-4 w-4 text-[var(--teal)]" />
            <h2 className="text-sm font-bold text-[var(--ink)]">المحادثات السابقة</h2>
          </div>

          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={onStartNewChat}
              className="inline-flex items-center gap-1 rounded-lg bg-[var(--teal)] text-white px-2.5 py-1.5 text-xs font-semibold hover:bg-[var(--teal2)] transition-colors"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>محادثة جديدة</span>
            </button>
            <button
              type="button"
              onClick={() => setMobileSidebarOpen(false)}
              aria-label="إغلاق القائمة"
              className="p-1.5 rounded-lg text-[var(--mut)] hover:bg-[var(--hover-row)] md:hidden"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="flex-1 overflow-y-auto p-3 space-y-2">
          {sessions.length === 0 ? (
            <p className="text-xs text-[var(--mut)] text-center py-10">
              لا توجد محادثات سابقة بعد.
            </p>
          ) : (
            sessions.map((session) => (
              <div
                key={session.id}
                onClick={() => void onPickSession(session.id)}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    void onPickSession(session.id);
                  }
                }}
                className={`flex items-center justify-between gap-2 p-3 rounded-xl border cursor-pointer transition-colors ${
                  session.id === activeSessionId
                    ? 'bg-[var(--in-bg)] border-[var(--teal)]/45 shadow-xs'
                    : 'bg-[var(--card)] border-[var(--line)] hover:bg-[var(--hover-row)]'
                }`}
              >
                <span className="text-xs font-medium text-[var(--ink)] truncate flex-1">
                  {session.title}
                </span>
                <button
                  type="button"
                  onClick={(e) => void onRemoveSession(e, session.id)}
                  aria-label="حذف المحادثة"
                  className="p-1 rounded hover:bg-[var(--bad-bg)] text-[var(--mut)] hover:text-[var(--bad)] transition-colors shrink-0"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))
          )}
        </div>
      </aside>

      {/* Main Chat Area */}
      <section className="flex-1 flex flex-col min-w-0 bg-[var(--bg)]">
        {/* Chat Header */}
        <header className="px-4 sm:px-5 py-3 bg-[var(--teal)] text-white flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 min-w-0">
            <button
              type="button"
              onClick={() => setMobileSidebarOpen(true)}
              aria-label="فتح سجل المحادثات"
              className="p-1.5 rounded-lg hover:bg-white/15 transition-colors md:hidden"
            >
              <History className="h-4 w-4" />
            </button>

            <div className="h-9 w-9 rounded-full bg-white/15 flex items-center justify-center shrink-0">
              <Bot className="h-5 w-5 text-[var(--gold-light)]" />
            </div>

            <div className="min-w-0">
              <h1 className="text-sm sm:text-base font-bold leading-tight truncate">
                {activeSession ? activeSession.title : 'مساعد بنك NileOps الذكي'}
              </h1>
              <p className="text-[11px] text-white/80 truncate">
                السياسات والمنتجات ومتابعة الطلبات والحسابات
              </p>
            </div>
          </div>

          <Link
            to="/dashboard"
            className="inline-flex items-center gap-1.5 rounded-lg border border-white/40 px-3 py-1.5 text-xs font-semibold text-white hover:bg-white/10 transition-colors shrink-0"
          >
            <ArrowRight className="h-3.5 w-3.5" />
            <span>العودة للوحة التحكم</span>
          </Link>
        </header>

        {/* Messages Scroll Area */}
        <div className="flex-1 overflow-y-auto p-4 sm:p-6 space-y-4">
          {isLoadingHistory ? (
            <div className="flex items-center justify-center py-16 text-[var(--mut)] gap-2">
              <Loader2 className="h-5 w-5 animate-spin" />
              <span className="text-sm">جاري تحميل المحادثة...</span>
            </div>
          ) : messages.length === 0 ? (
            <div className="max-w-2xl mx-auto bg-[var(--card)] border border-[var(--line)] rounded-2xl p-5 text-sm leading-relaxed text-[var(--ink)]">
              مرحباً بك في مساعد بنك NileOps الذكي. يمكنك سؤالي عن منتجات وسياسات البنك أو متابعة طلباتك وحساباتك.
            </div>
          ) : (
            <div className="max-w-3xl mx-auto space-y-4">
              {messages.map((msg) => {
                const isUser = msg.role === 'user';
                return (
                  <div
                    key={msg.id}
                    className={`flex flex-col ${isUser ? 'items-start' : 'items-end'}`}
                  >
                    <div
                      className={`max-w-[85%] rounded-2xl px-4 py-3 text-sm leading-relaxed break-words ${
                        isUser
                          ? 'bg-[var(--teal)] text-white rounded-br-sm whitespace-pre-wrap'
                          : 'bg-[var(--card)] text-[var(--ink)] border border-[var(--line)] rounded-bl-sm'
                      }`}
                    >
                      {isUser ? msg.content : <MarkdownMessage content={msg.content} />}
                    </div>

                    {!isUser && msg.sources && msg.sources.length > 0 && (
                      <div className="flex flex-wrap gap-1.5 mt-1.5 max-w-[85%]">
                        {msg.sources.map((src) => (
                          <span
                            key={src}
                            className="text-[11px] px-2.5 py-0.5 rounded-full bg-[var(--in-bg)] text-[var(--teal2)] border border-[var(--teal)]/15"
                          >
                            {SOURCE_LABELS[src] || src}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {isSending && !messages.some((m) => m.id.startsWith('temp-assistant-')) && (
            <div className="max-w-3xl mx-auto flex justify-end">
              <div className="bg-[var(--card)] border border-[var(--line)] rounded-2xl rounded-bl-sm px-4 py-3 flex items-center gap-2 text-xs text-[var(--mut)]">
                <Loader2 className="h-4 w-4 animate-spin text-[var(--teal)]" />
                <span>{streamingStatus || 'جاري البحث وإعداد الرد...'}</span>
              </div>
            </div>
          )}

          {error && (
            <div className="max-w-3xl mx-auto bg-[var(--bad-bg)] text-[var(--bad)] border border-[var(--bad)]/20 rounded-xl px-4 py-2.5 text-xs">
              {error}
            </div>
          )}

          <div ref={messagesEndRef} />
        </div>

        {/* Composer */}
        <div className="p-3 sm:p-4 bg-[var(--card)] border-t border-[var(--line)]">
          <div className="max-w-3xl mx-auto">
            <ChatComposer
              value={input}
              onChange={setInput}
              onSubmit={submitMessage}
              disabled={isSending}
              maxHeight={180}
            />
          </div>
        </div>
      </section>
    </div>
  );
};
