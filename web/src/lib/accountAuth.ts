import { createClient, type Session } from '@supabase/supabase-js'
import {
  type AccountLoginResponse,
  completeAccountLogin,
  fetchAccountLoginContext,
  fetchAccountLoginStatus,
  setAccountLoginVerifier,
} from './api'
import { isDesktopRuntime } from './desktop'

const storageKey = (loginId: string) => `rdst-account-${loginId}`

function projectUrl(authUrl: string): string {
  return authUrl.replace(/\/auth\/v1\/?$/, '')
}

function authClient(context: AccountLoginResponse) {
  return createClient(projectUrl(context.auth_url), context.publishable_key, {
    auth: {
      autoRefreshToken: false,
      detectSessionInUrl: false,
      flowType: 'pkce',
      persistSession: true,
      storageKey: storageKey(context.login_id),
    },
  })
}

// The PKCE verifier the auth client keeps for this sign-in, in its own storage format.
function storedCodeVerifier(loginId: string): string | null {
  const raw = window.localStorage.getItem(
    `${storageKey(loginId)}-code-verifier`
  )
  if (!raw) return null
  let value: unknown = raw
  try {
    value = JSON.parse(raw)
  } catch {
    /* stored unencoded */
  }
  return typeof value === 'string' ? (value.split('/')[0] ?? null) : null
}

// On desktop the emailed or OAuth link returns to RDST's local server, which finishes the
// sign-in with this verifier even if this window has reloaded or moved on. A hosted
// sign-in, on a server opened at a hostname, finishes on Readyset's pages and the server
// collects the result with this verifier.
async function handOverCodeVerifier(context: AccountLoginResponse) {
  if (!isDesktopRuntime() && !context.hosted) return
  const verifier = storedCodeVerifier(context.login_id)
  if (verifier)
    await setAccountLoginVerifier(context.login_id, context.state, verifier)
}

export async function sendAccountMagicLink(
  context: AccountLoginResponse,
  email: string
): Promise<void> {
  const { error } = await authClient(context).auth.signInWithOtp({
    email,
    options: { emailRedirectTo: context.callback_url },
  })
  if (error) throw error
  await handOverCodeVerifier(context)
}

export async function startAccountOAuth(
  context: AccountLoginResponse,
  provider: 'google'
): Promise<void> {
  const { data, error } = await authClient(context).auth.signInWithOAuth({
    provider,
    options: {
      redirectTo: context.callback_url,
      skipBrowserRedirect: true,
    },
  })
  if (error) throw error
  if (!data.url)
    throw new Error('Readyset sign-in returned no authorization URL')
  await handOverCodeVerifier(context)
  if (isDesktopRuntime()) {
    window.open(data.url, '_blank', 'noopener,noreferrer')
  } else {
    window.location.assign(data.url)
  }
}

export const startAccountGoogleOAuth = (context: AccountLoginResponse) =>
  startAccountOAuth(context, 'google')

function clearTemporarySession(loginId: string): void {
  const prefix = storageKey(loginId)
  for (let index = window.localStorage.length - 1; index >= 0; index -= 1) {
    const key = window.localStorage.key(index)
    if (key?.startsWith(prefix)) window.localStorage.removeItem(key)
  }
}

// Readyset's "Back to RDST" link lands here after a hosted sign-in, which the server
// finishes on its own; wait for it rather than exchanging anything in this browser.
async function waitForHostedSignIn(
  loginId: string
): Promise<{ state: string; detail: string }> {
  const deadline = Date.now() + 60_000
  let result = await fetchAccountLoginStatus(loginId)
  while (result.state === 'running' && Date.now() < deadline) {
    await new Promise((resolve) => window.setTimeout(resolve, 1_000))
    result = await fetchAccountLoginStatus(loginId)
  }
  clearTemporarySession(loginId)
  if (result.state === 'running') {
    throw new Error(
      'Readyset sign-in is still finishing. Try again in a moment.'
    )
  }
  if (result.state !== 'success') {
    throw new Error(result.detail || 'Readyset sign-in failed')
  }
  return result
}

export async function completeAccountRedirect(
  loginId: string,
  callbackUrl?: string
): Promise<{ state: string; detail: string }> {
  const context = await fetchAccountLoginContext(loginId)
  const params = callbackUrl
    ? new URL(callbackUrl).searchParams
    : new URLSearchParams(window.location.search)
  const oauthError = params.get('error_description') ?? params.get('error')
  if (oauthError) throw new Error(oauthError)
  const code = params.get('code')
  if (!code && context.hosted) return waitForHostedSignIn(loginId)
  if (!code) throw new Error('Supabase returned no authorization code')
  const client = authClient(context)
  const { data, error } = await client.auth.exchangeCodeForSession(code)
  if (error) throw error
  const session: Session | null = data.session
  if (!session?.access_token || !session.refresh_token) {
    throw new Error('Supabase did not return an account session')
  }
  let result = await completeAccountLogin(
    loginId,
    context.state,
    session.access_token,
    session.refresh_token,
    session.expires_in ?? 3600
  )
  for (
    let attempt = 0;
    result.state === 'running' && attempt < 8;
    attempt += 1
  ) {
    await new Promise((resolve) =>
      window.setTimeout(resolve, Math.min(4_000, 500 * 2 ** attempt))
    )
    result = await fetchAccountLoginStatus(loginId)
  }
  if (result.state === 'running') {
    throw new Error(
      result.detail || 'Readyset sign-in is still completing. Try again.'
    )
  }
  if (result.state !== 'success') {
    clearTemporarySession(loginId)
    throw new Error(result.detail || 'Readyset sign-in failed')
  }
  clearTemporarySession(loginId)
  // Drop the spent code from the address bar, only while still on the callback page: by
  // now the page may have moved on to where the sign-in started, and rewriting that
  // address would send the user back to the sign-in form. The router's own state stays.
  if (!callbackUrl && window.location.pathname === '/account-login')
    window.history.replaceState(window.history.state, '', '/account-login')
  return result
}
