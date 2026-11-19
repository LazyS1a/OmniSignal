import { useState, type ReactNode } from 'react';
import { QueryClient, QueryClientProvider, focusManager, keepPreviousData, useQuery } from '@tanstack/react-query';
import { request } from './api';

focusManager.setEventListener(notify => {
  const visible = () => notify();
  document.addEventListener('visibilitychange', visible);
  return () => document.removeEventListener('visibilitychange', visible);
});

// The provider exists only while authenticated. Each login gets a fresh cache.
export function SessionQueries({ children }: { children: ReactNode }) {
  const [client] = useState(() => new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnReconnect: false, gcTime: 0 } },
  }));
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

export function statusKey(path: string, revision = 0) { return ['status', path, revision] as const; }

type Polling<T> = {
  interval?: number; revision?: number; enabled?: boolean; timeoutMs?: number;
  refreshWhenVisible?: boolean; afterFirstSuccess?: boolean;
  valid?: (value: T) => boolean;
};

export function useStatusQuery<T>(path: string, options: Polling<T> = {}) {
  return useQuery({
    queryKey: statusKey(path, options.revision),
    enabled: options.enabled,
    queryFn: async ({ signal }) => {
      const deadline = options.timeoutMs ? AbortSignal.any([signal, AbortSignal.timeout(options.timeoutMs)]) : signal;
      const value = await request<T>(path, 'GET', undefined, deadline);
      if (options.valid && !options.valid(value)) throw new Error('状态数据无效');
      return value;
    },
    placeholderData: keepPreviousData,
    refetchOnWindowFocus: options.refreshWhenVisible ?? false,
    refetchInterval: query => options.afterFirstSuccess && !query.state.data ? false : options.interval ?? false,
    refetchIntervalInBackground: false,
  });
}
