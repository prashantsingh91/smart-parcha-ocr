/**
 * Convert a PNG (or image) base64 string to a single-page PDF base64 string.
 * Used so the frontend sends PDF to the API for OCR (API accepts PDF).
 */
import { jsPDF } from 'jspdf'

/**
 * @param {string} imageBase64 - base64-encoded PNG (no data URL prefix)
 * @returns {Promise<string>} base64-encoded PDF
 */
export function imageBase64ToPdfBase64(imageBase64) {
  const dataUrl = `data:image/png;base64,${imageBase64}`
  return new Promise((resolve, reject) => {
    const img = new Image()
    img.crossOrigin = 'anonymous'
    img.onload = () => {
      try {
        const w = img.naturalWidth
        const h = img.naturalHeight
        const doc = new jsPDF({ unit: 'px', format: [w, h], hotfixes: ['px_scaling'] })
        doc.addImage(dataUrl, 'PNG', 0, 0, w, h)
        const out = doc.output('datauristring')
        const pdfBase64 = out.indexOf(',') >= 0 ? out.split(',')[1] : out
        resolve(pdfBase64)
      } catch (e) {
        reject(e)
      }
    }
    img.onerror = () => reject(new Error('Failed to load image for PDF conversion'))
    img.src = dataUrl
  })
}
