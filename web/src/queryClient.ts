import { QueryClient } from '@tanstack/react-query'

// The app's one Query cache, shared with route loaders that prefetch into it.
export const queryClient = new QueryClient({ defaultOptions: { queries: { refetchOnWindowFocus: true } } })
