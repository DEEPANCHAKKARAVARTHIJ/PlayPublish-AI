import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import CreativeAssets from './CreativeAssets'

afterEach(cleanup)

describe('CreativeAssets', () => {
  it('labels generated design output and makes a deterministic asset request', async () => {
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      let data: unknown = {}
      if (path.endsWith('/assets')) data = []
      else if (path.endsWith('/assets/templates')) data = { device_readiness: { available: false, devices: [], message: 'ADB unavailable' } }
      else if (path.endsWith('/screenshot-scenarios')) data = []
      else if (path.endsWith('/builds')) data = []
      else if (path.endsWith('/google-play/manifests')) data = []
      else if (path.endsWith('/assets/generate')) data = { id: 'asset-1' }
      return { ok: true, json: async () => data, blob: async () => new Blob() } as Response
    })
    render(<CreativeAssets applicationId="app-1" applicationName="Safari" api={api as never} />)
    expect(await screen.findByText(/Generated designs are never labeled gameplay/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Generate asset' }))
    await waitFor(() => expect(api).toHaveBeenCalledWith('/applications/app-1/assets/generate', expect.objectContaining({ method: 'POST' })))
    expect(await screen.findByText('Generated image saved. This is a design asset, not a gameplay screenshot.')).toBeInTheDocument()
  })
})
