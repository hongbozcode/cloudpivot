FROM python:3.11.14-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-liberation fonts-noto-cjk libreoffice-calc libreoffice-impress libreoffice-writer \
    nodejs npm ocrmypdf pandoc poppler-utils tesseract-ocr-eng tesseract-ocr-chi-sim unzip zip \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir \
    defusedxml==0.7.1 markitdown[xlsx]==0.1.5 openpyxl==3.1.5 pandas==2.3.3 \
    pdf2image==1.17.0 pdfplumber==0.11.8 pypdf==6.1.1 python-docx==1.2.0 \
    python-pptx==1.0.2 pytesseract==0.3.13 reportlab==4.4.4
RUN npm install --prefix /opt/cloudpivot --omit=dev --ignore-scripts --no-audit --no-fund \
    docx@9.5.1 exceljs@4.4.0 pptxgenjs@4.0.1 && npm cache clean --force
RUN apt-get update && apt-get install -y --no-install-recommends python3-uno \
    && rm -rf /var/lib/apt/lists/*

COPY content/skills/pdf/ /opt/cloudpivot/skills/pdf/
COPY content/skills/pptx/ /opt/cloudpivot/skills/pptx/
COPY content/skills/xlsx/ /opt/cloudpivot/skills/xlsx/
COPY content/skills/docx/ /opt/cloudpivot/skills/docx/
COPY content/skills/ANTHROPIC_SOURCE.md content/skills/ANTHROPIC_THIRD_PARTY_NOTICES.md /opt/cloudpivot/skills/
COPY --chmod=0644 docker/document/runner.py /opt/cloudpivot/runner.py
COPY --chmod=0644 docker/document/render.py /opt/cloudpivot/render.py

ENV HOME=/tmp NODE_PATH=/opt/cloudpivot/node_modules PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/python3", "-I", "/opt/cloudpivot/runner.py"]
