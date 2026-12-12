import pypdfium2 as pdfium

if __name__ == "__main__":
    for f in [r"inputs/Financials 24-25(standalone).pdf", r"inputs/CLL FY 2022-23 Standalone Financials.pdf"]:
        doc = pdfium.PdfDocument(f)
        pages_with_text = 0
        for i in range(len(doc)):
            page = doc[i]
            tp = page.get_textpage()
            if tp.count_rects() > 0:
                pages_with_text += 1
        print(f"{f.split('/')[-1]}: {len(doc)} pages, {pages_with_text} with text")
