import { useCallback, useEffect, useRef, useState } from 'react';
import {
  createChatSession,
  deleteChatSession,
  getChatMessages,
  listChatSessions,
  sendChatMessageStream,
} from '@/lib/chatApi';
import type { ChatMessage, ChatSession } from '@/types';

export const SOURCE_LABELS: Record<string, string> = {
  'accounts_guide.md': 'دليل الحسابات',
  'cards_guide.md': 'دليل البطاقات',
  'kyc_policy.md': 'سياسة KYC',
  'documents_requirements.md': 'شروط المستندات',
  'request_lifecycle_and_sla.md': 'حالات الطلبات',
  'fees_and_limits.md': 'الرسوم والحدود',
  'general_policies_and_support.md': 'السياسات والدعم',
  'faq.md': 'الأسئلة الشائعة',
  'db:requests': 'طلباتك',
  'db:validation_results': 'نتائج الفحص',
  'db:documents': 'مستندات الطلب',
  'db:bank_accounts': 'حساباتك البنكية',
};

const DRAFTS_STORAGE_KEY = 'nileops_chat_drafts';
const NEW_DRAFT_KEY = '__new__';

function readStoredDrafts(): Record<string, string> {
  try {
    const raw = sessionStorage.getItem(DRAFTS_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as Record<string, string>;
    }
  } catch {
    // Ignore storage read failures
  }
  return {};
}

function writeStoredDrafts(drafts: Record<string, string>): void {
  try {
    sessionStorage.setItem(DRAFTS_STORAGE_KEY, JSON.stringify(drafts));
  } catch {
    // Ignore storage write failures
  }
}

export interface UseCustomerChatOptions {
  initialSessionId?: string | null;
  startFresh?: boolean;
  autoLoad?: boolean;
  onSessionActivated?: (sessionId: string | null) => void;
}

export function useCustomerChat(options: UseCustomerChatOptions = {}) {
  const {
    initialSessionId = null,
    startFresh = false,
    autoLoad = true,
    onSessionActivated,
  } = options;

  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(
    startFresh ? null : initialSessionId
  );
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [isLoadingHistory, setIsLoadingHistory] = useState(false);
  const [isSending, setIsSending] = useState(false);
  const [streamingStatus, setStreamingStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [drafts, setDrafts] = useState<Record<string, string>>(readStoredDrafts);

  const draftKey = activeSessionId ?? NEW_DRAFT_KEY;
  const input = drafts[draftKey] ?? '';

  const updateDraft = useCallback((key: string, val: string) => {
    setDrafts((prev) => {
      const next = { ...prev };
      if (val) {
        next[key] = val;
      } else {
        delete next[key];
      }
      writeStoredDrafts(next);
      return next;
    });
  }, []);

  const setInput = useCallback(
    (val: string) => {
      updateDraft(draftKey, val);
    },
    [draftKey, updateDraft]
  );

  const onSessionActivatedRef = useRef(onSessionActivated);

  useEffect(() => {
    onSessionActivatedRef.current = onSessionActivated;
  }, [onSessionActivated]);

  const loadSessions = useCallback(
    async (preferredSessionId?: string | null, preferFresh?: boolean) => {
      await Promise.resolve();
      setIsLoadingHistory(true);
      setError(null);
      try {
        const existing = await listChatSessions();
        setSessions(existing);

        if (preferFresh) {
          setActiveSessionId(null);
          setMessages([]);
          onSessionActivatedRef.current?.(null);
          return;
        }

        const targetSession =
          (preferredSessionId && existing.find((s) => s.id === preferredSessionId)) ||
          existing[0] ||
          null;

        if (targetSession) {
          setActiveSessionId(targetSession.id);
          const msgs = await getChatMessages(targetSession.id);
          setMessages(msgs);
          onSessionActivatedRef.current?.(targetSession.id);
        } else {
          setActiveSessionId(null);
          setMessages([]);
          onSessionActivatedRef.current?.(null);
        }
      } catch {
        setError('تعذر تحميل المحادثات السابقة. يمكنك بدء محادثة جديدة.');
      } finally {
        setIsLoadingHistory(false);
      }
    },
    []
  );

  useEffect(() => {
    if (!autoLoad) return;
    let active = true;
    const init = async () => {
      await Promise.resolve();
      if (active) {
        await loadSessions(initialSessionId, startFresh);
      }
    };
    void init();
    return () => {
      active = false;
    };
  }, [autoLoad, initialSessionId, startFresh, loadSessions]);

  const handleNewSession = useCallback(() => {
    setError(null);
    setActiveSessionId(null);
    setMessages([]);
    onSessionActivatedRef.current?.(null);
  }, []);

  const handleSelectSession = useCallback(async (sessionId: string) => {
    setError(null);
    setActiveSessionId(sessionId);
    onSessionActivatedRef.current?.(sessionId);
    setIsLoadingHistory(true);
    try {
      const msgs = await getChatMessages(sessionId);
      setMessages(msgs);
    } catch {
      setError('تعذر تحميل رسائل هذه المحادثة.');
    } finally {
      setIsLoadingHistory(false);
    }
  }, []);

  const handleDeleteSession = useCallback(
    async (sessionId: string) => {
      setError(null);
      try {
        await deleteChatSession(sessionId);
        updateDraft(sessionId, '');
        const remaining = sessions.filter((s) => s.id !== sessionId);
        setSessions(remaining);
        if (activeSessionId === sessionId) {
          if (remaining.length > 0) {
            const nextId = remaining[0].id;
            setActiveSessionId(nextId);
            onSessionActivatedRef.current?.(nextId);
            const msgs = await getChatMessages(nextId);
            setMessages(msgs);
          } else {
            setActiveSessionId(null);
            setMessages([]);
            onSessionActivatedRef.current?.(null);
          }
        }
      } catch {
        setError('تعذر حذف المحادثة.');
      }
    },
    [activeSessionId, sessions, updateDraft]
  );

  const handleSend = useCallback(
    async (rawText: string): Promise<boolean> => {
      const trimmed = rawText.trim();
      if (!trimmed || isSending) return false;

      const originDraftKey = activeSessionId ?? NEW_DRAFT_KEY;
      updateDraft(originDraftKey, '');

      setError(null);
      setIsSending(true);
      setStreamingStatus(null);

      const nowIso = new Date().toISOString();
      const tempUserId = `temp-user-${Date.now()}`;
      const tempAssistantId = `temp-assistant-${Date.now()}`;
      const optimisticUserMsg: ChatMessage = {
        id: tempUserId,
        session_id: activeSessionId || 'pending',
        role: 'user',
        content: trimmed,
        created_at: nowIso,
      };
      setMessages((prev) => [...prev, optimisticUserMsg]);

      let createdFreshSessionId: string | null = null;
      try {
        let sessionId = activeSessionId;
        if (!sessionId) {
          const created = await createChatSession();
          sessionId = created.id;
          createdFreshSessionId = sessionId;
          setActiveSessionId(sessionId);
        }

        const resolvedSessionId = sessionId;
        const turn = await sendChatMessageStream(resolvedSessionId, trimmed, {
          onStatus: (statusMessage) => {
            setStreamingStatus(statusMessage);
          },
          onDelta: (chunk) => {
            setStreamingStatus(null);
            setMessages((prev) => {
              const idx = prev.findIndex((m) => m.id === tempAssistantId);
              if (idx === -1) {
                return [
                  ...prev,
                  {
                    id: tempAssistantId,
                    session_id: resolvedSessionId,
                    role: 'assistant',
                    content: chunk,
                    created_at: new Date().toISOString(),
                  },
                ];
              }
              const updated = [...prev];
              updated[idx] = {
                ...updated[idx],
                content: updated[idx].content + chunk,
              };
              return updated;
            });
          },
        });

        setSessions((prev) => {
          const filtered = prev.filter((s) => s.id !== turn.session.id);
          return [turn.session, ...filtered];
        });
        setMessages((prev) => [
          ...prev.filter((m) => m.id !== tempUserId && m.id !== tempAssistantId),
          turn.user_message,
          turn.assistant_message,
        ]);
        onSessionActivatedRef.current?.(turn.session.id);
        return true;
      } catch {
        if (createdFreshSessionId) {
          try {
            await deleteChatSession(createdFreshSessionId);
          } catch {
            // Best-effort cleanup of empty draft session
          }
          setActiveSessionId(null);
        }
        setMessages((prev) =>
          prev.filter((m) => m.id !== tempUserId && m.id !== tempAssistantId)
        );
        updateDraft(originDraftKey, rawText);
        setError('حدث خطأ أثناء الاتصال بالمساعد الذكي. يرجى المحاولة مرة أخرى.');
        return false;
      } finally {
        setIsSending(false);
        setStreamingStatus(null);
      }
    },
    [activeSessionId, isSending, updateDraft]
  );

  return {
    sessions,
    activeSessionId,
    messages,
    input,
    setInput,
    isLoadingHistory,
    isSending,
    streamingStatus,
    error,
    setError,
    loadSessions,
    handleNewSession,
    handleSelectSession,
    handleDeleteSession,
    handleSend,
  };
}
