import os
import requests
from bs4 import BeautifulSoup

# Target the official UPSC exam notification table page directly
upsc_url = "https://www.upsc.gov.in/exams-related-info/exam-notification/archives"

request_headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

print("Fetching archives directly from the official UPSC server...")
response = requests.get(upsc_url, headers=request_headers)

if response.status_code == 200:
    soup = BeautifulSoup(response.text, "html.parser")
    pdf_link = None

    # UPSC formats notifications inside table data tags. We look for 'Civil Services' and '2026'
    for link in soup.find_all("a", href=True):
        href_text = link.get_text(strip=True)
        url_path = link["href"]
        
        if "2026" in url_path or "2026" in href_text:
            if ".pdf" in url_path:
                # Resolve relative paths to absolute URLs if necessary
                pdf_link = url_path if url_path.startswith("http") else f"https://www.upsc.gov.in{url_path}"
                break

    if pdf_link:
        print(f"Success! Targeted PDF found: {pdf_link}")
        print("Downloading package...")
        
        pdf_file = requests.get(pdf_link, headers=request_headers)
        with open("UPSC_2026_Syllabus.pdf", "wb") as output:
            output.write(pdf_file.content)
        print("Done! PDF saved locally as 'UPSC_2026_Syllabus.pdf'")
    else:
        print("Could not locate a 2026 structural PDF link on the primary archive page.")
else:
    print(f"Failed to query the government portal. Status Code: {response.status_code}")
