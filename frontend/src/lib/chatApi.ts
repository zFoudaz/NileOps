import api from '@/lib/api';
import type { ChatMessage, ChatSession, ChatTurnResponse } from '@/types';

export interface ChatStreamCallbacks {
  onStatus?: (message: string) => void;
  onDelta?: (chunk: string) => void;
}

export async function createChatSession(title?: string): Promise<ChatSession> {
  const { data } = await api.post<ChatSession>('/chat/sessions', title ? { title } : {});
  return data;
}

export async function listChatSessions(): Promise<ChatSession[]> {
  const { data } = await api.get<ChatSession[]>('/chat/sessions');
  return data;
}

export async function getChatMessages(sessionId: string): Promise<ChatMessage[]> {
  const { data } = await api.get<ChatMessage[]>(`/chat/sessions/${sessionId}/messages`);
  return data;
}

export async function sendChatMessage(sessionId: string, content: string): Promise<ChatTurnResponse> {
  const { data } = await api.post<ChatTurnResponse>(`/chat/sessions/${sessionId}/messages`, {
    content,
  });
  return data;
}

export async function sendChatMessageStream(
  sessionId: string,
  content: string,
  callbacks: ChatStreamCallbacks = {}
): Promise<ChatTurnResponse> {
  const baseUrl = (api.defaults.baseURL || 'http://localhost:8000/api').replace(/\/+$/, '');
  const token = localStorage.getItem('token');

  const response = await fetch(`${baseUrl}/chat/sessions/${sessionId}/messages/stream`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify({ content }),
  });

  if (response.status === 401) {
    localStorage.removeItem('token');
    const currentPath = window.location.pathname;
    if (currentPath !== '/login' && currentPath !== '/register') {
      window.location.href = '/login';
    }
    throw new Error('Unauthorized');
  }

  if (!response.ok || !response.body) {
    throw new Error(`Stream request failed (${response.status})`);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let finalTurn: ChatTurnResponse | null = null;

  const processFrame = (rawFrame: string) => {
    const dataLines = rawFrame
      .split('\n')
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice(5).trimStart());

    if (dataLines.length === 0) return;

    const payload = JSON.parse(dataLines.join('\n')) as {
      type?: string;
      message?: string;
      content?: string;
      detail?: string;
      session?: ChatSession;
      user_message?: ChatMessage;
      assistant_message?: ChatMessage;
    };

    if (payload.type === 'status' && payload.message) {
      callbacks.onStatus?.(payload.message);
    } else if (payload.type === 'delta' && payload.content) {
      callbacks.onDelta?.(payload.content);
    } else if (payload.type === 'done' && payload.session && payload.user_message && payload.assistant_message) {
      finalTurn = {
        session: payload.session,
        user_message: payload.user_message,
        assistant_message: payload.assistant_message,
      };
    } else if (payload.type === 'error') {
      throw new Error(payload.detail || 'Stream error');
    }
  };

  while (true) {
    const { value, done } = await reader.read();
    if (value) {
      buffer += decoder.decode(value, { stream: !done }).replace(/\r\n/g, '\n');
      let sepIdx = buffer.indexOf('\n\n');
      while (sepIdx !== -1) {
        const frame = buffer.slice(0, sepIdx);
        buffer = buffer.slice(sepIdx + 2);
        if (frame.trim()) {
          processFrame(frame);
        }
        sepIdx = buffer.indexOf('\n\n');
      }
    }
    if (done) {
      if (buffer.trim()) {
        processFrame(buffer);
      }
      break;
    }
  }

  if (!finalTurn) {
    throw new Error('Stream ended before final response');
  }

  return finalTurn;
}

export async function deleteChatSession(sessionId: string): Promise<void> {
  await api.delete(`/chat/sessions/${sessionId}`);
}
