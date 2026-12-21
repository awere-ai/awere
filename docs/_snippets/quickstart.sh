awere-sdk example turn-based demo
cd demo
awere-sdk pack turn-based
awere install turn-based/build/
awere run turn-based-setup --plan
awere run turn-based-setup
awere read summary turn-based-setup
awere read evidence turn-based-setup --jsonl
