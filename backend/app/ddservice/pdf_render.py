"""Render one PDF page in an isolated process; reuses the intranet demo's PDFium stack."""
import sys


def main():
    import pypdfium2 as pdfium
    from pdf_geometry import effective_dpi
    source, page_number, output = sys.argv[1:]
    document = pdfium.PdfDocument(source)
    try:
        page = document[int(page_number) - 1]
        try:
            width, height = page.get_size()
            bitmap = page.render(scale=effective_dpi(width, height) / 72)
            try:
                image = bitmap.to_pil()
                try:
                    image.save(output, format='PNG')
                finally:
                    image.close()
            finally:
                bitmap.close()
        finally:
            page.close()
    finally:
        document.close()


if __name__ == '__main__':
    main()
