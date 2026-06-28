import React, { useRef, useEffect, useState, useCallback, forwardRef, useImperativeHandle } from 'react'

const CAPTURE_INTERVAL_MS = 1500

const Canvas = forwardRef(function Canvas(
  { sessionId, ocrEnabled, clearTick, onStatus, onError, onFrame, onHasDrawn },
  ref
) {
  const canvasRef = useRef(null)
  const [drawing, setDrawing] = useState(false)
  const [hasDrawn, setHasDrawn] = useState(false)
  const intervalRef = useRef(null)
  const inFlightRef = useRef(false)

  const getCtx = useCallback(() => {
    const canvas = canvasRef.current
    return canvas ? canvas.getContext('2d') : null
  }, [])

  const resetCanvas = useCallback(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return
    ctx.fillStyle = '#ffffff'
    ctx.fillRect(0, 0, canvas.width, canvas.height)
    ctx.strokeStyle = '#1a1a2e'
    ctx.lineWidth = 3
    ctx.lineCap = 'round'
  }, [])

  useEffect(() => {
    resetCanvas()
  }, [resetCanvas])

  useEffect(() => {
    if (clearTick === undefined) return
    resetCanvas()
    setDrawing(false)
    setHasDrawn(false)
    inFlightRef.current = false
    onError?.(null)
    onStatus?.(ocrEnabled ? 'Watching' : 'Stopped')
    onHasDrawn?.(false)
  }, [clearTick, resetCanvas, onError, onStatus, ocrEnabled])

  useImperativeHandle(ref, () => ({
    getSnapshot() {
      const canvas = canvasRef.current
      if (!canvas) return null
      const dataUrl = canvas.toDataURL('image/png')
      const base64 = dataUrl.split(',')[1]
      return base64 || null
    },
  }), [])

  const onMouseDown = (e) => {
    const ctx = getCtx()
    if (!ctx) return
    const rect = canvasRef.current.getBoundingClientRect()
    const x = e.clientX - rect.left
    const y = e.clientY - rect.top
    ctx.beginPath()
    ctx.moveTo(x, y)
    setDrawing(true)
    setHasDrawn(true)
    onHasDrawn?.(true)
  }

  const onMouseMove = (e) => {
    if (!drawing) return
    const ctx = getCtx()
    if (!ctx) return
    const rect = canvasRef.current.getBoundingClientRect()
    const x = e.clientX - rect.left
    const y = e.clientY - rect.top
    ctx.lineTo(x, y)
    ctx.stroke()
  }

  const captureNow = useCallback(() => {
    const canvas = canvasRef.current
    if (!canvas || !hasDrawn || !ocrEnabled || inFlightRef.current) return
    const dataUrl = canvas.toDataURL('image/png')
    const base64 = dataUrl.split(',')[1]
    if (!base64) return
    inFlightRef.current = true
    onStatus?.('Processing')
    Promise.resolve()
      .then(() => onFrame?.(base64))
      .catch(() => {
        onStatus?.('Error')
        onError?.('Backend unreachable — is the server running on port 8010?')
      })
      .finally(() => {
        inFlightRef.current = false
      })
  }, [hasDrawn, ocrEnabled, onStatus, onError, onFrame])

  const onMouseUp = () => {
    setDrawing(false)
    captureNow()
  }
  const onMouseLeave = () => setDrawing(false)

  useEffect(() => {
    if (!sessionId) return
    intervalRef.current = setInterval(captureNow, CAPTURE_INTERVAL_MS)
    return () => {
      if (intervalRef.current) clearInterval(intervalRef.current)
    }
  }, [sessionId, captureNow])

  return (
    <div className="canvas-wrap">
      <canvas
        ref={canvasRef}
        width={600}
        height={500}
        onMouseDown={onMouseDown}
        onMouseMove={onMouseMove}
        onMouseUp={onMouseUp}
        onMouseLeave={onMouseLeave}
        style={{ cursor: 'crosshair', display: 'block', background: '#ffffff', borderRadius: 8, border: '1px solid #ccc' }}
      />
      <p style={{ marginTop: 8, fontSize: 14, color: '#888' }}>
        Draw prescription here. Transcription updates every ~1–2s while OCR is running.
      </p>
    </div>
  )
})

export default Canvas
