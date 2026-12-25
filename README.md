# 杞╁摜 AI 鏅鸿兘浣撳钩鍙?
> 褰撳墠鐗堟湰锛?.1.0-dev锛堢涓€闃舵楠ㄦ灦锛?
## 椤圭洰鐩爣
寤鸿涓€涓敱鎬绘寚鎸ョ粺涓€璋冨害銆佸涓笓涓氭櫤鑳戒綋鍗忎綔銆佸叡浜蹇嗕笌鐭ヨ瘑搴撱€佸伐鍏锋帴鍏ュ拰瀹夊叏鐩戠潱缁勬垚鐨勬湰鍦颁紭鍏?AI 骞冲彴銆?
## 褰撳墠闃舵
宸插缓绔嬫櫤鑳戒綋娉ㄥ唽銆佽鍒欒矾鐢便€佸畨鍏ㄧ瓥鐣ャ€佷换鍔＄姸鎬佷笌瀹¤銆丼QLite 椤圭洰璁板繂銆佸彲鎻掓嫈妯″瀷鎺ュ彛銆佹€绘寚鎸ヤ换鍔￠摼璺拰鍙楅檺鏅鸿兘浣撹鍒掕繍琛屾鏋躲€傚綋鍓嶆ā鍨嬩粎涓虹绾?Mock锛涗笓涓氭櫤鑳戒綋淇濇寔绂佺敤銆傛病鏈夌湡瀹炴ā鍨嬭皟鐢ㄣ€佸伐鍏锋墽琛屻€佷氦鏄撴垨閮ㄧ讲鑳藉姏銆?
## 涓冧釜瑙掕壊
鎬绘寚鎸ャ€佸叏鐞冩儏鎶ャ€侀噺鍖栫爺绌躲€佺爺鍙戝伐绋嬨€佺數鑴戣嚜鍔ㄥ寲銆佸晢涓氳繍钀ャ€佸畨鍏ㄧ洃鐫ｃ€傚畨鍏ㄧ洃鐫ｄ负绛栫暐瑙掕壊锛屼笉鍙綋浣滄櫘閫氭墽琛屽櫒銆備笓涓氭櫤鑳戒綋鍙湁鍦ㄦ敞鍐岃〃鏄惧紡鍚敤涓旇兘鍔涙潈闄愬尮閰嶆椂鎵嶅彲杩涘叆瑙勫垝澶勭悊鍣ㄣ€?
## 鏈湴寮€鍙?Python 3.12+锛屽綋鍓嶄粎渚濊禆鏍囧噯搴擄細
```powershell
$env:PYTHONPATH = "$PWD\src"
py -3 -m unittest discover -s tests -v
py -3 -m xg_platform.cli agents
py -3 -m xg_platform.cli plan "姊崇悊骞冲彴鏋舵瀯" --domain engineering
py -3 -m xg_platform.cli submit "鏁寸悊椤圭洰鏂囨。" --domain general --action read_project
py -3 -m xg_platform.cli tasks
py -3 -m xg_platform.cli audit
```

## 瀹夊叏杈圭晫
- AgentRuntime 褰撳墠鍙敓鎴愯鍒掞紝涓嶈闂枃浠躲€佺綉缁溿€乻hell 鎴栧閮ㄥ伐鍏枫€?- 鏈敞鍐屻€佹湭鍚敤銆佽兘鍔涜秺鏉冦€佺己灏戝鐞嗗櫒鐨勬櫤鑳戒綋浼氳鎷掔粷銆?- 妯″瀷杈撳嚭涓嶆瀯鎴愭巿鏉冿紱submit 鍙櫥璁颁换鍔″苟鐢熸垚瑙勫垝锛屼笉鎵ц浠诲姟銆?- 涓嶄繚瀛?API Key锛屼笉璁块棶澶栭儴妯″瀷 API锛屼笉浜х敓 API 璐圭敤銆?- 涓嶅湪娌℃湁鏄庣‘鎺堟潈鏃跺彂璧蜂粯娆俱€佽处鎴峰彉鏇淬€佺湡瀹炰氦鏄撱€佸垹闄ゆ垨瀵瑰閮ㄧ讲銆?- 閲忓寲椤圭洰淇濇寔鐙珛锛屼笉瑕嗙洊鍘熸湁绛栫暐鍜岀姸鎬併€?
鎬绘寚鎸ュ凡鎺ュ叆瑙勫垯寮忎换鍔℃媶瑙ｄ笌鍗忎綔缁撴灉姹囨€伙紱瑙勫垯浠呯敓鎴愰瑙堬紝涓撲笟鏅鸿兘浣撲粛淇濇寔绂佺敤銆傜湡瀹炴ā鍨?API銆丮CP銆佺數鑴戝伐鍏锋墽琛屽櫒銆乄eb 鎺у埗鍙板拰鍚庡彴璋冨害鍧囦负鍚庣画宸ヤ綔銆?
## 鍏变韩璁板繂鏉冮檺
鍏变韩璁板繂浣跨敤 SQLite 瀛樺偍锛屽苟閫氳繃 `SharedMemoryService` 鏍￠獙鏅鸿兘浣撴敞鍐岃〃涓殑 `memory.read` / `memory.write` 鏉冮檺銆傚綋鍓嶆€绘寚鎸ュ彲璇诲啓锛屽畨鍏ㄧ洃鐫ｅ彧璇伙紝涓撲笟瑙掕壊淇濇寔绂佺敤銆傝蹇嗗彧閫氳繃鏄惧紡 API 璋冪敤鍐欏叆骞惰褰曟潵婧愶紝涓嶈嚜鍔ㄩ噰闆嗗璇濇垨鍑嵁銆傝妯″潡鐩墠鏄湰鍦?Python 鏈嶅姟鎺ュ彛锛屽皻鏈帴鍏?Web 鎺у埗鍙版垨鍚庡彴鑷姩閲囬泦銆?

## OpenAI 瀹樻柟閫傞厤灞傦紙绂荤嚎鍑嗗锛?鏂板 `openai_adapter.py`锛氫粎鍏佽瀹樻柟 HTTPS API 鍦板潃鍜屾湰鍦版ā鍨嬬櫧鍚嶅崟锛岀敓鎴?Responses API 璇锋眰璁″垝锛屽苟闄愬埗杈撳叆銆佽緭鍑轰笌鏈湴璇锋眰鍑嗗娆℃暟銆傚綋鍓?`send()` 琚‖鎬х鐢紝涓嶈鍙栧瘑閽ャ€佷笉璇诲彇鐜鍙橀噺銆佷笉鑱旂綉銆佷笉浜х敓璐圭敤锛涚湡瀹?API 灏氭湭鎺ュ叆銆傝瑙?`docs/OPENAI_ADAPTER.md`銆?
鏈疆杩涗竴姝ュ姞鍥烘ā鍨嬭緭鍏ラ暱搴︽牎楠屽拰 Provider 鍝嶅簲缁撴瀯鏍￠獙锛汷penAI 妯″瀷 ID 宸叉寜瀹樻柟鐩綍澶嶆牳銆傛敞鎰忥細褰撳墠璇锋眰娆℃暟闄愬埗涓嶆槸璐圭敤涓婇檺锛岀湡瀹?API 浠嶅畬鍏ㄧ鐢紝姝ｅ紡鍚敤鍓嶈繕闇€璐圭敤鐔旀柇鍜屽崟鐙巿鏉冦€?
## 鏈疆鏂板鐨勭绾垮畨鍏ㄦā鍧?
- `cost_guard.py`锛歋QLite 璐圭敤棰勭暀/缁撶畻璐︽湰锛屽寘鍚崟娆°€佹棩銆佹湀纭笂闄愮殑绂荤嚎閫昏緫娴嬭瘯銆?- `credential_store.py`锛氬嚟鎹帴鍙ｅ崰浣嶏紝榛樿鎷掔粷璁块棶锛涘皻鏈繛鎺?Windows Credential Manager/DPAPI銆?- `provider_resilience.py`锛氭ā鍨嬫晠闅滃垎绫伙紱鑷姩閲嶈瘯鍏抽棴銆?- 褰撳墠娌℃湁鐪熷疄妯″瀷缃戠粶璋冪敤銆佸瘑閽ヨ闂€丄PI 璐﹀崟鎴栬垂鐢ㄣ€傞绠楁ā鍧楀皻鏈帴鍏ヤ紶杈撳眰锛屼笉鑳借涓哄湪绾?API 鐨勫凡鐢熸晥鐔旀柇鍣ㄣ€?
## 璐圭敤闂搁棬妯℃嫙閾捐矾鏇存柊

鏂板娴嬭瘯涓撶敤 `GuardedMockFlow`锛岄獙璇佽垂鐢ㄩ鐣欏彂鐢熷湪妯″瀷璋冪敤涔嬪墠銆侀绠椾笉瓒虫椂妯″瀷涓嶄細琚皟鐢ㄣ€丮ock 缁撴潫鍚庢寜鏄惧紡 Token 鐢ㄩ噺缁撶畻銆備环鏍煎揩鐓у甫瀹屾暣鎸囩汗骞跺疄鏂借繃鏈熸牎楠岋紱璐︽湰鏀寔鏌ヨ寰呭鐞嗛鐣欏拰閲嶅惎鎭㈠銆傝鍔熻兘鍙帴绂荤嚎 Mock锛屼笉鏄凡鍚敤鐨勭湡瀹?API 璐圭敤淇濇姢銆?

## 闃舵鐘舵€佹洿鏂帮紙2026-12-18锛?
绗竴闃舵宸ョ▼鍩虹嚎宸查€氳繃甯﹂檺鍒堕獙鏀讹細骞冲彴鍥炲綊娴嬭瘯 99/99銆乂2 瀹夊叏娴嬭瘯 20/20锛屾渶鏂板钩鍙颁笌 V2 ZIP 澶囦唤瀹屾暣鎬ф鏌ラ€氳繃銆傝缁嗚寖鍥翠笌鏈畬鎴愯兘鍔涜 `docs/PHASE1_ACCEPTANCE.md`銆?
绗簩闃舵鎸?`docs/PHASE2_PLAN.md` 鎺ㄨ繘锛屽綋鍓嶅厛鍋氱绾挎ā鍨嬬綉鍏崇紪鎺掑拰鏁呴殰娉ㄥ叆娴嬭瘯銆傜湡瀹?API 缃戠粶浼犺緭銆佺湡瀹炲嚟鎹闂€佽垂鐢ㄦ敮鍑恒€佸閮ㄥ啓鎿嶄綔銆佷氦鏄撳拰鍏紑閮ㄧ讲缁х画榛樿鍏抽棴銆?

## 绗簩闃舵 2.1a锛氱绾挎ā鍨嬬綉鍏?
宸插鍔犲彧鎺ュ彈绮剧‘ MockProvider 鐨勭绾跨綉鍏筹紝鏁村悎璐圭敤棰勭暀/缁撶畻銆佽姹備笌骞跺彂闄愬埗銆佽緭鍏ラ檺鍒跺拰澶辫触鍒嗙被銆傛柊澧炴祴璇?10/10 閫氳繃锛屽钩鍙板洖褰?109/109 閫氳繃銆傚畠灏氭湭鎺ュ叆鎬绘寚鎸ョ敓浜ч摼璺紝涓嶈鍙栧瘑閽ャ€佷笉鑱旂綉銆佷笉浜х敓 API 璐圭敤銆傝瑙?`docs/OFFLINE_MODEL_GATEWAY.md`銆?
CommanderService 鐜板彲閫夋敞鍏ョ绾跨綉鍏崇敤浜庢祴璇曪紱鍙湁鏄惧紡鎻愪緵 Token 棰勭畻涓庢ā鎷熺敤閲?fixture 鎵嶄細璋冪敤锛岀己灏?fixture 浼氭嫆缁濅笖涓嶅洖閫€銆傞粯璁ゆ瀯閫犳柟寮忎笉鍙橈紱楂橀闄╀换鍔′笉璋冪敤缃戝叧锛屾ā鍨嬭緭鍑轰笉鑳芥巿鏉冩墽琛屻€傚畬鏁撮檺鍒惰 `docs/OFFLINE_MODEL_GATEWAY.md`銆?

## 绗簩闃舵鏈€鏂扮姸鎬?
绂荤嚎妯″瀷缃戝叧宸叉帴鍏ユ€绘寚鎸ュ彲閫夋祴璇曡矾寰勩€傝垂鐢ㄨ处鏈敮鎸?SQLite pending 棰勭暀閲嶅惎鎭㈠鍜屽彲閫夊箓绛夐敭锛涢噸澶嶅箓绛夐敭浼氬湪妯″瀷 Provider 璋冪敤鍓嶈鎷掔粷銆傚綋鍓嶅钩鍙板畬鏁寸绾挎祴璇曚负 115/115 閫氳繃銆傜湡瀹炴ā鍨嬩紶杈撱€佸瘑閽ヨ鍙栥€佺綉缁滆皟鐢ㄥ拰浠樿垂浠嶄繚鎸佸叧闂紱缃戝叧璇锋眰娆℃暟閰嶉灏氭湭璺ㄩ噸鍚寔涔呭寲锛屼笉鑳戒綔涓虹湡瀹?API 璐圭敤鎺у埗銆?

绗簩闃舵 2.1d锛氱绾挎ā鍨嬬綉鍏崇殑姣忔棩璇锋眰娆℃暟鐜板凡鍐欏叆 SQLite锛屾寜 UTC 鏃ユ湡鎸佷箙鍖栵紝鏀寔璺ㄧ綉鍏抽噸寤烘仮澶嶅拰骞跺彂鍘熷瓙闄愰銆傚钩鍙板畬鏁存祴璇?119/119 閫氳繃銆傚綋鍓嶅彧鎺ュ彈绮剧‘ MockProvider锛涚湡瀹炵綉缁溿€佸嚟鎹拰 API 璐圭敤浠嶅叧闂€?\n\n绗簩闃舵 2.3a锛氭柊澧炲彧璇诲伐鍏风綉鍏虫巿鏉冮鏋讹紝鍏峰鏄惧紡 allowlist銆佽兘鍔涙牎楠屻€佸崟娆″鎵圭エ鎹€佸弬鏁扮粦瀹氬拰瀹¤銆傚皻鏈敞鍐屼换浣曠敓浜?Handler锛涗笉杩炴帴鏂囦欢绯荤粺銆乻hell銆丮CP 鎴栫綉缁溿€傚畬鏁存祴璇?128/128 閫氳繃銆?
绗簩闃舵 2.3b锛氬伐鍏峰鎵圭エ鎹柊澧?TTL锛涘伐鍏锋墽琛屽墠蹇呴』鍏堟垚鍔熷啓鍏?started 瀹¤琛岋紱瀹¤鍐欏叆澶辫触涓嶆墽琛?Handler銆傛柊澧炶垂鐢?璇锋眰绛栫暐閰嶇疆鎸囩汗骞剁粦瀹氳处鏈紝閰嶇疆婕傜Щ fail closed銆傚畬鏁存祴璇?141/141 閫氳繃锛涚綉缁滃鍏ラ潤鎬佹鏌ラ€氳繃銆傚皻鏃犵敓浜у伐鍏?Handler锛屽己鍒惰秴鏃堕殧绂诲緟瀹炵幇銆?
## Make 浠诲姟鎻愭鎺ユ敹锛堜粎绂荤嚎閫傞厤锛?
骞冲彴鐜板寘鍚?HMAC 璁よ瘉銆佹寔涔?nonce 闃查噸鏀俱€乼ask_id 骞傜瓑鐨勪换鍔℃彁妗堟牳蹇冿紝浠ュ強榛樿 loopback-only 鐨?WSGI HTTP 閫傞厤鍣ㄣ€侶TTP 閫傞厤鍣ㄥ皻鏈寕杞芥垨鍚姩锛屼笉鐩戝惉浠讳綍绔彛锛涙病鏈夌湡瀹炲瘑閽ャ€乀LS銆佸閮ㄧ綉缁滆矾寰勬垨 Make 鑱旇皟銆侻ake 鍦烘櫙缁х画淇濇寔鍏抽棴銆備紶杈撳眰杈圭晫鍜屾湭瀹屾垚鏉′欢瑙?`docs/TASK_INTAKE_API.md` 涓?`docs/TASK_INTAKE_HTTP.md`銆傚綋鍓嶅畬鏁寸绾挎祴璇曚负 175/175 閫氳繃銆?
Task storage concurrency guarantees: see `docs/TASK_STORE.md`.


## Runtime data backup and recovery
Runtime data backup and isolated restore: see `docs/RUNTIME_BACKUP_RECOVERY.md` (component-consistent snapshots; destination ACL must be verified before use).


## ToolGateway isolated Worker integration

ToolGateway has three bounded project read-only Handler IDs (directory listing, UTF-8 text read, and test-result read) registered through the authenticated Windows Gateway Service Host executor. Durable audit precedes Worker startup; hard timeouts and unknown outcomes are recorded. The tool factory is currently exercised by tests only: no production service startup/composition calls it, and Win32 Worker process creation remains disabled by default. See docs/PROJECT_READONLY_TOOLS.md, docs/TOOL_GATEWAY.md, and docs/TOOL_GATEWAY_ISOLATED_WORKER.md.


## 鍑嵁绠＄悊瀹夊叏杈圭晫

`credential_store.py` 褰撳墠鎻愪緵涓ユ牸閫昏緫鍚嶇О/Secret 杈撳叆鏍￠獙涓庨粯璁ゆ嫆缁濊闂殑 `DisabledCredentialStore`銆傜绾?Fake 浠呭瓨鍦ㄤ簬娴嬭瘯涓紱Windows Credential Manager / DPAPI 灏氭湭鎺ュ叆銆傛病鏈夎鍙栫湡瀹炲瘑閽ャ€佺幆澧冨彉閲忔垨鍙戣捣 API 璇锋眰銆傝璁″彇鑸嶈 `docs/CREDENTIAL_STORE_DESIGN.md`銆?

## Project read-only Gateway service composition

See [docs/PROJECT_READONLY_GATEWAY_SERVICE.md](docs/PROJECT_READONLY_GATEWAY_SERVICE.md). The explicit composition root exposes only the three bounded project read-only tools and hard-disables Worker process creation; it does not install or activate a Windows service.

