<h1 align="center">code-review-graph</h1>

<p align="center">
  <a href="https://trendshift.io/repositories/23329?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-23329" target="_blank" rel="noopener noreferrer">
    <img src="https://trendshift.io/api/badge/repositories/23329" alt="tirth8205%2Fcode-review-graph | Trendshift" width="250" height="55" /></a>
</p>

<p align="center">
  <strong>एक स्थानीय कोड नॉलेज ग्राफ़, जो MCP के ज़रिए AI कोडिंग टूल्स को सटीक रिव्यू संदर्भ देता है।</strong>
</p>
<p align="center">
  <a href="README.md">English</a> |
  <a href="README.zh-CN.md">简体中文</a> |
  <a href="README.ja-JP.md">日本語</a> |
  <a href="README.ko-KR.md">한국어</a> |
  <a href="README.hi-IN.md">हिन्दी</a>
</p>

<p align="center">
  <a href="https://pypi.org/project/code-review-graph/"><img src="https://img.shields.io/pypi/v/code-review-graph?style=flat-square&color=blue" alt="PyPI"></a>
  <a href="https://pepy.tech/project/code-review-graph"><img src="https://img.shields.io/pepy/dt/code-review-graph?style=flat-square" alt="Downloads"></a>
  <a href="https://github.com/tirth8205/code-review-graph/stargazers"><img src="https://img.shields.io/github/stars/tirth8205/code-review-graph?style=flat-square" alt="Stars"></a>
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square" alt="MIT Licence"></a>
  <a href="https://github.com/tirth8205/code-review-graph/actions/workflows/ci.yml"><img src="https://github.com/tirth8205/code-review-graph/actions/workflows/ci.yml/badge.svg?branch=staging" alt="CI"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%2B-blue.svg?style=flat-square" alt="Python 3.10+"></a>
  <a href="https://modelcontextprotocol.io/"><img src="https://img.shields.io/badge/MCP-compatible-green.svg?style=flat-square" alt="MCP"></a>
  <a href="https://code-review-graph.com"><img src="https://img.shields.io/badge/website-code--review--graph.com-blue?style=flat-square" alt="Website"></a>
  <a href="https://discord.gg/3p58KXqGFN"><img src="https://img.shields.io/badge/discord-join-5865F2?style=flat-square&logo=discord&logoColor=white" alt="Discord"></a>
</p>

<p align="center">
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md">उपयोग</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md">कमांड</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/FAQ.md">सामान्य प्रश्न</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/TROUBLESHOOTING.md">समस्या निवारण</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/FEATURES.md">नया क्या है</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/CHANGELOG.md">बदलाव सूची</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/GITHUB_ACTION.md">GitHub Action</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md">बेंचमार्क</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/INDEX.md">सभी दस्तावेज़</a>
</p>

<br>

एक बदलाव का रिव्यू करने के लिए AI कोडिंग टूल अक्सर कोडबेस का बड़ा हिस्सा दोबारा पढ़ते हैं। `code-review-graph` [Tree-sitter](https://tree-sitter.github.io/tree-sitter/) से कोड का नक्शा बनाता है, आपके काम करते-करते उसे अद्यतन रखता है, और [MCP](https://modelcontextprotocol.io/) के ज़रिए छोटा, सटीक संदर्भ देता है, ताकि असिस्टेंट सिर्फ़ वही फ़ाइलें पढ़े जिन्हें बदलाव छूता है।

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram1_before_vs_after.png" alt="टोकन की समस्या: flask का पूरा कॉर्पस पढ़ने पर 143,594 टोकन लगते हैं, ग्राफ़ का उत्तर 2,196 टोकन लेता है (65 गुना कम)" width="85%" /></p>

**यह क्या करता है**

- **आपके कोड का नक्शा बनाता है।** फ़ंक्शन, क्लास, इम्पोर्ट, कॉल और टेस्ट मिलकर एक ग्राफ़ बनते हैं।
- **बताता है कि बदलाव क्या तोड़ सकता है।** जिन कॉलर, आश्रितों और टेस्ट तक वह पहुँच सकता है, जोखिम स्कोर के साथ।
- **अद्यतन रहता है।** हुक और watch मोड सिर्फ़ बदली हुई फ़ाइलों को दोबारा पार्स करते हैं।
- **आपके AI टूल के साथ काम करता है।** एक `install` हर मिले टूल को सेट कर देता है।
- **आपकी मशीन पर रहता है।** एक SQLite फ़ाइल, कोई क्लाउड सेवा नहीं; क्लाउड एम्बेडिंग तभी चलती हैं जब आप चालू करें।

---

## जल्दी शुरुआत

Python 3.10+ चाहिए।

```bash
uv tool install code-review-graph      # or: pipx install / pip install code-review-graph
code-review-graph install              # set up the AI coding tools found on this machine
code-review-graph build                # parse the codebase
code-review-graph detect-changes --brief  # see what your last change touches
```

एडिटर या टूल को फिर से शुरू करें, फिर प्रोजेक्ट खोलें और असिस्टेंट से कहें:

```
Review my changes
```

`install` सिर्फ़ उन्हीं AI टूल को सेट करता है जो उसे मिलते हैं: हर एक के लिए एक MCP प्रविष्टि, और जहाँ टूल समर्थन करता है वहाँ हुक, स्किल और नियम फ़ाइल में एक नोट। `install --dry-run` हर बदलाव दिखाता है और कुछ नहीं लिखता। MCP प्रविष्टि और हुक code-review-graph की वही कॉपी चलाते हैं जिसने `install` चलाया, इसलिए अपग्रेड के बाद `install` फिर से चलाएँ। `code-review-graph uninstall` सब कुछ वापस कर देता है ([विकल्प](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#uninstall)), और `code-review-graph doctor` सेटअप जाँचता है और कुछ नहीं बदलता। पूरी जानकारी [उपयोग गाइड](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#installation) में है।

Codex के लिए `install` एक वैश्विक स्किल भी `$CODEX_HOME/skills/code-review-graph/` में रखता है (डिफ़ॉल्ट `~/.codex`)। यह पहले MCP टूल इस्तेमाल करता है, और MCP न हो तो केवल-पढ़ने वाला (read-only) CLI। WSL और Windows की अपनी-अपनी `CODEX_HOME` होती है, इसलिए उसी में इंस्टॉल करें जो काम चलाता है।

पुराने रिलीज़ से अपग्रेड कर रहे हैं? `install` फिर से चलाएँ और एक बार `build` चलाएँ; देखें [अपग्रेड करना](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#upgrading)।

### समर्थित प्लेटफ़ॉर्म

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram8_supported_platforms.png" alt="एक इंस्टॉल, हर प्लेटफ़ॉर्म: Codex, Claude Code, CodeBuddy Code, Cursor, Windsurf, Zed, Continue, OpenCode, MiMo Code, Antigravity, Gemini CLI, Qwen Code, Qoder, Kiro, GitHub Copilot, GitHub Copilot CLI, Hermes Agent और DeepSeek Harness को पहचानता है" width="85%" /></p>

सिर्फ़ एक प्लेटफ़ॉर्म सेट करने के लिए `--platform` के साथ `codex`, `claude-code`, `cursor`, `windsurf`, `zed`, `continue`, `opencode`, `mimo`, `antigravity`, `gemini-cli`, `qwen`, `kiro`, `qoder`, `copilot`, `copilot-cli`, `codebuddy`, `hermes` या `dsh` में से कोई एक दें:

```bash
code-review-graph install --platform cursor
code-review-graph install --platform codebuddy
```

इस तरह नाम दिया गया प्लेटफ़ॉर्म तब भी सेट होता है जब `install` उसे न ढूँढ पाए। हर एक अपना कॉन्फ़िग कहाँ रखता है, यह [उपयोग गाइड](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#supported-platforms) में है।

---

## यह कैसे काम करता है

Tree-sitter कोड को नोड (फ़ंक्शन, क्लास, इम्पोर्ट) और एज (कॉल, इनहेरिटेंस, टेस्ट) के ग्राफ़ में पार्स करता है। जब आप रिव्यू माँगते हैं, तो असिस्टेंट ग्राफ़ से वह सबसे छोटा फ़ाइल समूह पूछता है जिसे उसे पढ़ना है।

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram7_mcp_integration_flow.png" alt="असिस्टेंट ग्राफ़ का उपयोग कैसे करता है: उपयोगकर्ता रिव्यू माँगता है, असिस्टेंट MCP टूल बुलाता है, ग्राफ़ प्रभाव क्षेत्र और जोखिम स्कोर लौटाता है, असिस्टेंट सिर्फ़ प्रभावित फ़ाइलें पढ़ता है" width="80%" /></p>

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram2_architecture_pipeline.png" alt="आर्किटेक्चर पाइपलाइन: रिपॉज़िटरी → Tree-sitter पार्सर → SQLite ग्राफ़ → प्रभाव क्षेत्र → न्यूनतम रिव्यू समूह" width="100%" /></p>

### प्रभाव क्षेत्र का विश्लेषण

जब कोई फ़ाइल बदलती है, तो ग्राफ़ हर वह कॉलर, आश्रित और टेस्ट ढूँढता है जिस तक बदलाव पहुँच सकता है, और जोखिम का स्कोर देता है। असिस्टेंट पूरे प्रोजेक्ट के बजाय वही फ़ाइलें पढ़ता है।

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram3_blast_radius.png" alt="प्रभाव क्षेत्र: login() में बदलाव कॉलर, आश्रितों और टेस्ट तक फैलता है" width="70%" /></p>

### इंक्रीमेंटल अपडेट

Git हुक, एडिटर हुक और watch मोड ग्राफ़ को अद्यतन रखते हैं। हर अपडेट सिर्फ़ उन्हीं फ़ाइलों को दोबारा पार्स करता है जिनका SHA-256 हैश बदला है, और ग्राफ़ से उन पर निर्भर फ़ाइलें ढूँढता है। django (लगभग 3,000 फ़ाइलें) पर दो फ़ाइलों के संपादन में लगभग 2.5 सेकंड लगते हैं, जिनमें से ज़्यादातर प्रोसेस के शुरू होने का समय है ([यह कैसे मापा गया](https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md#incremental-update-latency))।

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram4_incremental_update.png" alt="इंक्रीमेंटल अपडेट प्रवाह: हुक या watch अपडेट git diff चलाता है, ग्राफ़ के एज से आश्रित मिलते हैं, और सिर्फ़ वही फ़ाइलें दोबारा पार्स होती हैं जिनका SHA-256 हैश बदला है" width="90%" /></p>

### भाषाएँ

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram9_language_coverage.png" alt="श्रेणी के अनुसार भाषा कवरेज: वेब, बैकएंड, सिस्टम्स, मोबाइल, स्क्रिप्टिंग, शेल, डोमेन, कॉन्फ़िग और अन्य, साथ में Jupyter और Databricks नोटबुक" width="90%" /></p>

Python, JavaScript और TypeScript, Go, Rust, Java, C और C++, C#, Ruby, Kotlin, Swift, PHP और बहुत सी और भाषाएँ, साथ में Jupyter और Databricks नोटबुक, और Terraform, Ansible, YAML, JSON तथा HTML जैसी फ़ाइलें। पूरी सूची, और हर एक में क्या इंडेक्स होता है, [उपयोग गाइड](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#supported-languages) में है।

जो भाषा सूची में नहीं है, उसके फ़ाइल एक्सटेंशन को `.code-review-graph/languages.toml` में साथ आए किसी Tree-sitter व्याकरण से जोड़ें; देखें [कस्टम भाषाएँ](https://github.com/tirth8205/code-review-graph/blob/main/docs/CUSTOM_LANGUAGES.md)।

### GitHub Action

यही रिव्यू CI में भी चलता है। Action आपके रनर पर ही ग्राफ़ बनाता है, कोई कोड कहीं नहीं भेजता, और हर पुल रिक्वेस्ट पर एक टिप्पणी को जोखिम स्कोर, प्रभावित प्रवाह और टेस्ट की कमियों के साथ अद्यतन रखता है। `fail-on-risk` इनपुट इसे मर्ज गेट बना देता है।

```yaml
# .github/workflows/code-review-graph.yml
on:
  pull_request:

permissions:
  contents: read
  pull-requests: write

jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: tirth8205/code-review-graph@v2.4.0.1
        with:
          github-token: ${{ secrets.GITHUB_TOKEN }}
```

इनपुट, जोखिम स्तर, कैशिंग और fork से आई पुल रिक्वेस्ट का सेटअप [GitHub Action गाइड](https://github.com/tirth8205/code-review-graph/blob/main/docs/GITHUB_ACTION.md) में है।

---

## बेंचमार्क

6 ओपन-सोर्स रिपॉज़िटरी में ग्राफ़ का उत्तर पूरा कोडबेस पढ़ने से लगभग **63 गुना** कम टोकन लेता है (माध्यिका; 35 गुना से 358 गुना तक, और 358 गुना fastapi का है, जो सबसे बड़ी है)। उस एजेंट के मुकाबले जो grep करके शीर्ष 3 फ़ाइलें पढ़ता है, पिछले माप में माध्यिका **6.65 गुना** थी। प्रभाव क्षेत्र का विश्लेषण औसत F1 **0.69** पाता है; उसका रिकॉल 1.0 एक ऊपरी सीमा है, क्योंकि सही उत्तर उसी ग्राफ़ से आता है।

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram5_benchmark_board.png" alt="6 रिपॉज़िटरी पर बेंचमार्क: प्रति प्रश्न टोकन कमी का माध्यिका लगभग 63 गुना (अधिकतम 358 गुना), ग्राफ़ से निकाले गए सही उत्तर के मुकाबले औसत प्रभाव F1 0.69" width="85%" /></p>

| रिपॉज़िटरी | स्नैपशॉट SHA | naive_corpus_tokens | avg graph_tokens | कमी |
|------|---|-----------------:|----------------:|----------:|
| fastapi | `22381558` | 948,793 | 2,653 | **357.6x** |
| flask | `a29f88ce` | 143,594 | 2,196 | **65.4x** |
| code-review-graph | `84bde354` | 208,821 | 3,190 | **65.5x** |
| gin | `5c00df8a` | 166,868 | 2,766 | **60.3x** |
| httpx | `b55d4635` | 142,356 | 2,661 | **53.5x** |
| express | `b4ab7d65` | 136,052 | 3,936 | **34.6x** |

हर पंक्ति 5 नमूना प्रश्नों का औसत है, जो 2026-08-02 को पिन किए गए SHA पर crg 2.3.7 से मापा गया। कमी `naive_corpus_tokens / avg graph_tokens` है। `code-review-graph` वाली पंक्ति एक पुराना स्नैपशॉट है; रिपॉज़िटरी अब कहीं बड़ी है।

ग्राफ़ पूरे कोडबेस के बजाय प्रश्न के अनुसार काटा गया हिस्सा लौटाता है: उस स्नैपशॉट पर 208,821 स्रोत टोकन प्रति प्रश्न लगभग 3,190 टोकन बन गए।

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram6_monorepo_funnel.png" alt="code-review-graph का 84bde354 स्नैपशॉट: 208,821 स्रोत टोकन सिमटकर लगभग 3,190 टोकन के ग्राफ़ उत्तर बनते हैं, प्रति प्रश्न टोकन लगभग 65 गुना कम" width="80%" /></p>

हर संख्या, हर रिपॉज़िटरी की तालिकाएँ और उन्हें फिर से बनाने के कमांड [बेंचमार्क दोहराना](https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md) में हैं।

### सीमाएँ

- **प्रभाव का "रिकॉल 1.0" चक्रीय है।** सही उत्तर उन्हीं ग्राफ़ एज से आता है जिन पर भविष्यवक्ता चलता है, इसलिए वह एक ऊपरी सीमा है।
- **छोटे, एक फ़ाइल वाले बदलाव।** छोटे से संपादन में ग्राफ़ का संदर्भ फ़ाइल पढ़ने से महँगा पड़ सकता है।
- **खोज क्रम।** कीवर्ड खोज आमतौर पर सही परिणाम ऊपर ले आती है, पर क्रम तय करने में सुधार बाकी है।
- **प्रवाह पहचान।** प्रवेश बिंदु Python और PHP/Laravel में सबसे अच्छे मिलते हैं; JavaScript और Go में सुधार बाकी है।
- **प्रिसिज़न बनाम रिकॉल।** प्रभाव विश्लेषण उन फ़ाइलों को भी दिखाता है जो प्रभावित हो सकती हैं, इसलिए बड़े ग्राफ़ में झूठे संकेत आते हैं।

---

## उपयोग

ग्राफ़ बन जाने के बाद आपका असिस्टेंट उसे अपने आप इस्तेमाल करता है। शेल से:

```bash
code-review-graph status                          # graph size and health
code-review-graph update                          # parse only what changed
code-review-graph watch                           # update on every save
code-review-graph detect-changes --brief --base main  # review a branch
code-review-graph visualize                       # interactive HTML graph
code-review-graph serve                           # MCP server (stdio)
```

- [हर कमांड और फ़्लैग](https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md#cli-commands)
- [30 MCP टूल, 5 प्रॉम्प्ट और स्किल](https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md#all-30-tools)
- [पर्यावरण चर और एम्बेडिंग प्रोवाइडर](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#environment-variables)
- [Docker या Podman से चलाएँ](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#run-with-docker-or-podman)
- [`crg-daemon` से कई रिपॉज़िटरी पर नज़र रखें](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#multi-repo-daemon)
- [Token Savings पैनल](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#context-savings)

### वैकल्पिक एक्स्ट्रा

कुछ सुविधाओं के लिए अतिरिक्त पैकेज चाहिए:

```bash
pip install "code-review-graph[embeddings]"          # Local vector embeddings (sentence-transformers)
pip install "code-review-graph[google-embeddings]"   # Google Gemini embeddings
pip install "code-review-graph[communities]"         # Community detection (igraph)
pip install "code-review-graph[enrichment]"          # Python call resolution with Jedi (then build --enrich)
pip install "code-review-graph[eval]"                # Evaluation benchmarks and SVG export (matplotlib)
pip install "code-review-graph[wiki]"                # ollama client (not used by the current wiki generator)
pip install "code-review-graph[all]"                 # All optional dependencies
```

---

## सामान्य प्रश्न और समस्या निवारण

अगर कुछ काम न करे, तो सबसे पहले `code-review-graph doctor` चलाएँ, ख़ासकर जब आपका AI टूल कहे कि ग्राफ़ "written by a newer code-review-graph"। यह PATH पर हर कॉपी, हर MCP प्रविष्टि और हुक जो संस्करण चलाते हैं, और ग्राफ़ की स्थिति दिखाता है, और कुछ नहीं बदलता। फिर [समस्या निवारण](https://github.com/tirth8205/code-review-graph/blob/main/docs/TROUBLESHOOTING.md) देखें।

LSP, RAG और grep से इसकी तुलना, और इसे कब इस्तेमाल न करें, यह [सामान्य प्रश्न](https://github.com/tirth8205/code-review-graph/blob/main/docs/FAQ.md) में है।

## योगदान

पुल रिक्वेस्ट `staging` (डिफ़ॉल्ट ब्रांच) पर भेजें। बदलाव `staging` → `testing` → `main` के क्रम में आगे बढ़ते हैं, और रिलीज़ `main` से टैग होते हैं। कोई भी प्रमोशन अपने आप नहीं होता: हर एक को कोई व्यक्ति देखता और मर्ज करता है। देखें [CONTRIBUTING.md](https://github.com/tirth8205/code-review-graph/blob/main/CONTRIBUTING.md#branching-and-promotion)।

```bash
git clone https://github.com/tirth8205/code-review-graph.git
cd code-review-graph
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

पार्सर में नई भाषा जोड़ने के लिए [भाषा समर्थन जोड़ना](https://github.com/tirth8205/code-review-graph/blob/main/CONTRIBUTING.md#adding-language-support) देखें।

## लाइसेंस

MIT। देखें [LICENSE](https://github.com/tirth8205/code-review-graph/blob/main/LICENSE)।

<p align="center">
<br>
<a href="https://code-review-graph.com">code-review-graph.com</a><br><br>
<code>pip install code-review-graph && code-review-graph install</code>
</p>
