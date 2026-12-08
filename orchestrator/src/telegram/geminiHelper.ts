/** Legacy Telegram jobs lack authoritative tenant/revision/budget mapping.
 * Keep the public call shape while blocking before any provider/network call.
 * This is a migration boundary, not an environment-toggle bypass.
 */
export class LegacyProviderMigrationRequiredError extends Error {
  readonly code = 'LEGACY_PROVIDER_MIGRATION_REQUIRED';
  constructor() {
    super('Luồng AI Telegram chưa được gắn quyền tổ chức và ngân sách. Hãy dùng luồng Production trên web; không tự xoay key hoặc thử lại provider.');
    this.name = 'LegacyProviderMigrationRequiredError';
  }
}

export function assertLegacyProviderMigrated(): never {
  throw new LegacyProviderMigrationRequiredError();
}

export interface GeminiRequestOptions {
  temperature?: number;
  responseMimeType?: 'application/json' | 'text/plain';
}

export async function generateContentWithFallback(
  prompt: string,
  options: GeminiRequestOptions = {}
): Promise<{ text: string; modelUsed: string }> {
  assertLegacyProviderMigrated();
}

export function cleanAndParseJson(rawText: string): any {
  if (!rawText) return null;
  let text = rawText.trim();
  
  // 1. Loại bỏ các khối code block markdown ```json ... ``` hoặc ``` ... ```
  if (text.includes('```')) {
    const lines = text.split('\n');
    const cleanedLines = [];
    let inCodeBlock = false;
    for (const line of lines) {
      if (line.trim().startsWith('```')) {
        inCodeBlock = !inCodeBlock;
        continue;
      }
      cleanedLines.push(line);
    }
    text = cleanedLines.join('\n').trim();
  }

  // 2. Tìm ký tự mở đầu JSON thực sự ( { hoặc [ )
  let firstCharIndex = -1;
  let openChar = '';
  let closeChar = '';
  for (let i = 0; i < text.length; i++) {
    if (text[i] === '{') {
      firstCharIndex = i;
      openChar = '{';
      closeChar = '}';
      break;
    } else if (text[i] === '[') {
      firstCharIndex = i;
      openChar = '[';
      closeChar = ']';
      break;
    }
  }

  if (firstCharIndex !== -1) {
    let depth = 0;
    let inString = false;
    let escapeNext = false;
    let matchingIndex = -1;
    for (let i = firstCharIndex; i < text.length; i++) {
      const char = text[i];
      if (escapeNext) {
        escapeNext = false;
        continue;
      }
      if (char === '\\') {
        escapeNext = true;
        continue;
      }
      if (char === '"') {
        inString = !inString;
        continue;
      }
      if (!inString) {
        if (char === openChar) {
          depth++;
        } else if (char === closeChar) {
          depth--;
          if (depth === 0) {
            matchingIndex = i;
            break;
          }
        }
      }
    }

    if (matchingIndex !== -1) {
      text = text.substring(firstCharIndex, matchingIndex + 1);
    } else {
      // Fallback nếu không tìm thấy matching brace/bracket
      const lastCloseIndex = text.lastIndexOf(closeChar);
      if (lastCloseIndex > firstCharIndex) {
        text = text.substring(firstCharIndex, lastCloseIndex + 1);
      }
    }
  }

  // 3. Tiến hành Parse JSON an toàn
  try {
    return JSON.parse(text);
  } catch (error: any) {
    // Dự phòng dấu phẩy thừa ở cuối các phần tử JSON (trailing commas)
    try {
      const relaxedText = text.replace(/,(\s*[}\]])/g, '$1');
      return JSON.parse(relaxedText);
    } catch {
      throw new Error(`JSON parse error: ${error.message} (Raw: ${rawText})`);
    }
  }
}
