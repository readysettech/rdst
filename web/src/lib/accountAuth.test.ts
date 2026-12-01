import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  completeAccountRedirect,
  sendAccountMagicLink,
  startAccountGoogleOAuth,
} from './accountAuth'
import {
  completeAccountLogin,
  fetchAccountLoginContext,
  fetchAccountLoginStatus,
  setAccountLoginVerifier,
} from './api'

const signInWithOtp = vi.fn()
const signInWithOAuth = vi.fn()
const exchangeCodeForSession = vi.fn()

vi.mock('@supabase/supabase-js', () => ({
  createClient: vi.fn(() => ({
    auth: { signInWithOtp, signInWithOAuth, exchangeCodeForSession },
  })),
}))

vi.mock('./api', async () => {
  const actual = await vi.importActual('./api')
  return {
    ...actual,
    completeAccountLogin: vi.fn(),
    fetchAccountLoginContext: vi.fn(),
    fetchAccountLoginStatus: vi.fn(),
    setAccountLoginVerifier: vi.fn(),
  }
})

const context = {
  login_id: 'login-1',
  state: 'state-1',
  auth_url: 'https://project.supabase.co/auth/v1',
  publishable_key: 'publishable',
  callback_url:
    'https://keyservice.example/account-auth/callback?login_id=login-1',
  expires_in: 600,
}

describe('RDST account authentication', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.spyOn(window, 'open').mockReturnValue(null)
    window.rdstDesktop = { isDesktop: true, platform: 'linux' }
    window.history.replaceState({}, '', '/account-login')
    signInWithOtp.mockResolvedValue({ error: null })
    signInWithOAuth.mockResolvedValue({
      data: { url: 'https://accounts.google.com/o/oauth2/auth' },
      error: null,
    })
    exchangeCodeForSession.mockResolvedValue({
      data: {
        session: {
          access_token: 'access',
          refresh_token: 'refresh',
          expires_in: 3600,
        },
      },
      error: null,
    })
    vi.mocked(fetchAccountLoginContext).mockResolvedValue(context)
    vi.mocked(completeAccountLogin).mockResolvedValue({
      state: 'success',
      detail: 'Signed in to Readyset',
    })
  })

  afterEach(() => {
    delete window.rdstDesktop
  })

  it('hands the desktop sign-in verifier to RDST so the link finishes it', async () => {
    signInWithOtp.mockImplementation(async () => {
      window.localStorage.setItem(
        'rdst-account-login-1-code-verifier',
        JSON.stringify('verifier-1')
      )
      return { error: null }
    })

    await sendAccountMagicLink(context, 'person@example.com')

    expect(setAccountLoginVerifier).toHaveBeenCalledWith(
      'login-1',
      'state-1',
      'verifier-1'
    )
    window.localStorage.clear()
  })

  it('sends magic links back through the Keyservice callback', async () => {
    await sendAccountMagicLink(context, 'person@example.com')

    expect(signInWithOtp).toHaveBeenCalledWith({
      email: 'person@example.com',
      options: { emailRedirectTo: context.callback_url },
    })
  })

  it('starts Google OAuth from RDST with the same callback', async () => {
    await startAccountGoogleOAuth(context)

    expect(signInWithOAuth).toHaveBeenCalledWith({
      provider: 'google',
      options: {
        redirectTo: context.callback_url,
        skipBrowserRedirect: true,
      },
    })
    expect(window.open).toHaveBeenCalledWith(
      'https://accounts.google.com/o/oauth2/auth',
      '_blank',
      'noopener,noreferrer'
    )
  })

  it('exchanges the returned PKCE code in RDST and completes pickup', async () => {
    window.history.replaceState(
      {},
      '',
      '/account-login?login_id=login-1&code=oauth-code'
    )

    const result = await completeAccountRedirect('login-1')

    expect(exchangeCodeForSession).toHaveBeenCalledWith('oauth-code')
    expect(completeAccountLogin).toHaveBeenCalledWith(
      'login-1',
      'state-1',
      'access',
      'refresh',
      3600
    )
    expect(result.state).toBe('success')
    expect(window.location.search).toBe('')
  })

  it('leaves the address alone once the page has moved on from the callback', async () => {
    window.history.replaceState(
      {},
      '',
      '/account-login?login_id=login-1&code=oauth-code'
    )
    // The page goes back to where sign-in started while the pickup is still finishing.
    vi.mocked(completeAccountLogin).mockImplementationOnce(async () => {
      window.history.pushState({}, '', '/database?panel=enable')
      return { state: 'success', detail: '' }
    })

    const result = await completeAccountRedirect('login-1')

    expect(result.state).toBe('success')
    expect(window.location.pathname).toBe('/database')
    expect(window.location.search).toBe('?panel=enable')
  })

  it('exchanges a desktop deep-link code without navigating the renderer', async () => {
    const result = await completeAccountRedirect(
      'login-1',
      'rdst-dev://account-login?login_id=login-1&code=desktop-code'
    )

    expect(exchangeCodeForSession).toHaveBeenCalledWith('desktop-code')
    expect(completeAccountLogin).toHaveBeenCalledWith(
      'login-1',
      'state-1',
      'access',
      'refresh',
      3600
    )
    expect(result.state).toBe('success')
    expect(window.location.pathname).toBe('/account-login')
  })

  it('polls a recoverable pickup and rejects a terminal failure', async () => {
    vi.mocked(completeAccountLogin).mockResolvedValue({
      state: 'running',
      detail: 'Keyservice is temporarily unavailable',
    })
    vi.mocked(fetchAccountLoginStatus).mockResolvedValue({
      state: 'failed',
      detail: 'This sign-in expired. Start again.',
    })

    await expect(
      completeAccountRedirect(
        'login-1',
        'rdst-dev://account-login?login_id=login-1&code=desktop-code'
      )
    ).rejects.toThrow('This sign-in expired')
    expect(fetchAccountLoginStatus).toHaveBeenCalledWith('login-1')
  })
  it('hands a hosted sign-in verifier to the server outside the desktop app', async () => {
    delete window.rdstDesktop
    signInWithOtp.mockImplementation(async () => {
      window.localStorage.setItem(
        'rdst-account-login-1-code-verifier',
        JSON.stringify('verifier-1')
      )
      return { error: null }
    })

    await sendAccountMagicLink(
      { ...context, hosted: true },
      'person@example.com'
    )

    expect(setAccountLoginVerifier).toHaveBeenCalledWith(
      'login-1',
      'state-1',
      'verifier-1'
    )
    window.localStorage.clear()
  })

  it('keeps a browser sign-in verifier in the browser when not hosted', async () => {
    delete window.rdstDesktop
    await sendAccountMagicLink(context, 'person@example.com')
    expect(setAccountLoginVerifier).not.toHaveBeenCalled()
  })

  it('waits for the server to finish a hosted sign-in that came back with no code', async () => {
    vi.mocked(fetchAccountLoginContext).mockResolvedValue({
      ...context,
      hosted: true,
    })
    vi.mocked(fetchAccountLoginStatus)
      .mockResolvedValueOnce({ state: 'running', detail: 'Finishing sign-in' })
      .mockResolvedValueOnce({
        state: 'success',
        detail: 'Signed in to Readyset',
      })
    window.history.replaceState({}, '', '/account-login?login_id=login-1')

    const result = await completeAccountRedirect('login-1')

    expect(result.state).toBe('success')
    expect(exchangeCodeForSession).not.toHaveBeenCalled()
    expect(completeAccountLogin).not.toHaveBeenCalled()
  })

  it('still needs a code for a sign-in that is not hosted', async () => {
    window.history.replaceState({}, '', '/account-login?login_id=login-1')
    await expect(completeAccountRedirect('login-1')).rejects.toThrow(
      'Supabase returned no authorization code'
    )
  })
})
