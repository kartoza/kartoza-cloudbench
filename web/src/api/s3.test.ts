/**
 * Tests for the S3 object listing (fetch stubbed).
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { getS3Objects } from './s3'

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status })
}

function object(key: string) {
  return { key, size: 1, lastModified: '2024', etag: 'e' }
}

function stubFetch(route: (url: string) => Response) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => route(String(input)))
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

describe('getS3Objects', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('reads every page, so the subfolders after 1,000+ files are listed too', async () => {
    const fetchMock = stubFetch((url) => {
      if (url.includes('continuationToken=t2')) {
        return json({
          objects: [object('waterdiepte/catalog.json')],
          prefixes: ['waterdiepte/layer-70mm-1h-0013/'],
          isTruncated: false,
        })
      }
      return json({
        objects: [object('waterdiepte/70mm_1h_0001.tif'), object('waterdiepte/70mm_1h_0002.tif')],
        prefixes: [],
        isTruncated: true,
        nextContinuationToken: 't2',
      })
    })

    const listed = await getS3Objects('c1', 'waterdiepte/')

    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(String(fetchMock.mock.calls[0][0])).toContain('prefix=waterdiepte%2F')
    expect(String(fetchMock.mock.calls[1][0])).toContain('prefix=waterdiepte%2F')
    // Folders first, then files, as before.
    expect(listed.map((item) => [item.key, item.isFolder])).toEqual([
      ['waterdiepte/layer-70mm-1h-0013/', true],
      ['waterdiepte/70mm_1h_0001.tif', false],
      ['waterdiepte/70mm_1h_0002.tif', false],
      ['waterdiepte/catalog.json', false],
    ])
  })

  it('lists the bucket top level with one request when it fits a page', async () => {
    const fetchMock = stubFetch(() => json({ objects: [object('a.tif')], prefixes: ['folder/'] }))

    const listed = await getS3Objects('c1')

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/s3\/objects\/c1$/)
    expect(listed.map((item) => item.key)).toEqual(['folder/', 'a.tif'])
  })
})
