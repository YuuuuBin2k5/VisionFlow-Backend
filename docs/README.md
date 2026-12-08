# 📚 VisionFlow Backend Engineering Documentation Hub

## Bộ kiến thức chuẩn

Bắt đầu tại [VisionFlow Architecture Handbook](../../docs/architecture/README.md): nghiệp vụ, kiến trúc mục tiêu, OOP/SOLID, workflow, nhiều kênh YouTube, Gemini, IDE và lộ trình triển khai. Các tài liệu cũ bên dưới giữ làm tham khảo; hiện trạng và mục tiêu được phân biệt trong handbook.

Chào mừng bạn đến với trung tâm tài liệu kỹ thuật & kiến trúc mã nguồn chính thức của **VisionFlow Backend Core**.

---

## 🗺️ Master Table of Contents

1. 🌐 [**01. Backend System Overview & Pro Developer Use-Case Specification**](01_BACKEND_SYSTEM_OVERVIEW_&_USE_CASES.md)  
   *Tầm nhìn hệ thống, sơ đồ UML Use Case, đặc tả kỹ thuật UC-01 ➔ UC-06.*

2. 🏗️ [**02. Backend Component Architecture & Pipeline Sequence Specs**](02_BACKEND_ARCHITECTURE_&_PIPELINE_ENGINEERING.md)  
   *Sơ đồ kiến trúc thành phần, sơ đồ UML Sequence B1-B7 và ma trận xử lý lỗi tự động.*

3. 🗄️ [**03. Database Data Models & Fernet Credential Vault Spec**](03_DATABASE_SCHEMA_VA_BAO_MAT_VAULT.md)  
   *Sơ đồ ERD cơ sở dữ liệu Neon Postgres, mô hình mã hóa Vault Fernet và chỉ mục truy vấn.*

4. 📢 [**04. Publisher Worker & Multi-Platform Social Media Integration**](04_PUBLISHER_WORKER_&_SOCIAL_INTEGRATION.md)  
   *Quy trình tự động gia hạn OAuth token và đăng tải video lên YouTube Shorts/TikTok/Reels.*

5. 🚀 [**05. Production Deployment Runbook & Cloud Infrastructure Spec**](05_DEPLOYMENT_RUNBOOK_&_CLOUD_INFRA.md)  
   *Hướng dẫn triển khai Render.com, Local Worker Daemon, Cloudflare R2 và GitHub Actions CI/CD.*

6. 🧩 [**06. Code-Graph-RAG & MCP Server Developer Manual**](06_CODE_GRAPH_RAG_MEMGRAPH_GUIDE.md)  
   *Hướng dẫn vận hành Đồ thị Tri thức CodeGraph, script `scripts/run_cgr.py` và MCP Server.*

7. 🛡️ [**07. Agency Agents Architecture & Security Guardrails Specification**](07_AGENCY_AGENTS_&_SECURITY_GUARDRAILS.md)  
   *Kiến trúc 4 Agent chuyên biệt (Engineering, Marketing, Product, Security) và quy trình quét AI Security Scanner.*

---

## 📁 Technical Assets
- 📄 [`assets/ToiUuGiongDocAI.docx`](assets/ToiUuGiongDocAI.docx): Tệp tài liệu nghiên cứu giọng đọc AI & hiệu ứng phụ đề gốc.
- 🖥️ [**Local Render Worker**](LOCAL_RENDER_WORKER.md): Chạy FFmpeg worker trên Windows, kết nối outbound tới backend đã deploy; không cần PostgreSQL/Tailscale cục bộ.
