import os, sys
os.environ["OPENAI_API_KEY"] = "mock"
sys.path.insert(0, "app")

import logging
logging.basicConfig(level=logging.INFO)

if __name__ == "__main__":
    from app.pdf_reader import extract_all_text

    pages = extract_all_text("inputs/Financials 24-25(standalone).pdf")
    print(f"Extracted {len(pages)} pages")
    if pages:
        print(f"Page 1 text length: {len(pages[0]['text'])}")
        print(f"First 300 chars: {repr(pages[0]['text'][:300])}")
