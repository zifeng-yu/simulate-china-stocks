"""Reviewed implementation hashes compatible with the sealed November 27 receipts."""

PRIOR_VALIDATOR = '4782ed104c806c9d052b83c47b97ff6cd31987ae341ec8a7d51ba139426adc09'
EQUIVALENT_VALIDATOR = 'e8a9638a392af3d1daa99d4f6b402eb395dd497c227b8d725d0ac275f816af54'
EQUIVALENT_SCHEDULER = '17d1b81963efda163eb582d827c12cdfdb1cb0d04ff05c8706f2e62385f950f0'
PRIOR_ARCHIVE_RULES = {'binding': 'a5f3215e8d23cb0a5d4918b678e6099f9d400a37af6d92fda32d20f1a794ea3a',
 'closure': '42a062fdc5a6395857bf18cbb0b3b066023c16dea41986a475393d89e335a0b4',
 'copy': 'c2e78a62fa14980dc864351e3f46942b6bdb95df375acdeb9f3f5e41540c8d35',
 'export': '55e83811be116e7540d510511ddd8745513a8b694782d2bcc2f0fa334b6d390c',
 'original': 'a14df07d18ffa33a84bc875f010fed9dc07c5dd6bcd4e7a60c4462c4e41a51fa'}

# Sealed proof refresh and archive scheduling preserve all captured creation checks.
REVIEWED_LINK_RULES = {'binding': 'e4482d4cbe170b9b1e902ca4f181c8e5511cbf5ebdd5d07e889bb9ac14082762',
 'closure': 'e476c3572ddfd9a713f68ef1ca07e9e500f3e83ad618eea504942590a56b50c2',
 'copy': 'c07f82deabf94c6f0363efdc746c91ff6d15f8fb4e334c3e372176b1b23745a7',
 # Acquisition dispatch changed; the export still checks the same saved evidence.
 'export': '839f663f5840b8b138ac74dcf3d3a7e79a980b1944984d0e296c90a7cf5d36ef',
 'original': 'aec2f6df257c681983783f8999a25e5343910ae85a144105a648ba5599c9b095'}

# Exact reviewed legacy envelope, never a blanket alias for its mixed issuer.
REVIEWED_LEGACY_SEALS = {'2a2d1c64bc68a7c7b835842f55284b3c17d522da355c58d1a1643290ff1f7d55':
                         'b6aa43e24c12675f15507c117828b4695fb8a40e0fe51d6b5ed416d00ab42c04'}
REVIEWED_SEALED_RULES = {'closure': 'a44dc473ca27a0e2612cdba14d9443ceceede2713e5fafe8b53db8d06c269a7f',
 'core': 'df75f973f93edcab060954087d137e4d6a5ce7cdc09eafa40b4c67fe56ae6300',
 'members': '986e7b99f7e998358b0c662e21ca0e6294dcb7ffa636da04019f6c9705dac519',
 'strategy': '49de328a037396baa8475540c8b77cdb73fc5d3163a56d04c85d8bc4ac482f19'}

# Raw per-phase hashes after the proof-discovery change, reviewed independently.
LOOKUP_COMPATIBLE_RULES = {'closure': '8cd7f647f9ec184304523d19058377b9f482c46432f6c397ad4f9b861693923d',
 'core': '722511c5ff54a402887a8650305bd369dcb50d79274a3858d10b84494856dc1b',
 'members': '99beded9fb21830b6ba9bdaaf1c7ce6c054ff26d810cc000db5751b1a4fa8e3d',
 'strategy': '186b166dfe25cb4bec0c1716094f328161ba43820acebe74b1b650e117e491c3'}

# 2026-12-14. Exact reviewed phase pairs only. Strict JSON canonical bytes,
# fixed-snapshot policy lookup and checkpoint tokens retain the same checks.
COMPATIBLE_PHASES = {
    ('core', '674ce6125b48757f4c379348f2e35e9eb78dfa162c120e0771cd835ea2d81535'):
        '3ecfb99329c5d19d124bd9853dc39e1c645afc49ac49c7d25422b71683723f64',
    ('members', 'bb041e37699961d7fe6037a1d860972958da263608935f822c6ad0fab2798f8d'):
        'ad8e2f9568cc9cd2111ed2667dad49430120abcc6a81f4037e759326ded48115',
    ('strategy', '8e94d363ce9a2acadc6c0fea05236f8c255d375e20608aa3e0153e96816bf16d'):
        'a255fbd967c31c878b4b022b56e7d081c74888d06bba9597074bbe5e68c0de64',
    ('closure', '48a876e933252f22a7fdd0023f7fd5c946259ea35f5cc1c60c124e93a4e520f4'):
        'ac99d784183542d64948ae7ffce239f1dda5ca99272e3914625b48c4d3b74e4c',
}

# Immutable report documents only. Never authorizes financial or archive proofs.
COMPATIBLE_REPORT_DOCUMENTS = {
    'da64fab81de60c735ec57557d4d93ed17164cf123dbd7b2748817c424233e75d':
        '2636f3fab8ac71a4fd571945f6a739d904cd1b336eef7aa5352a617106e8567f',
}

# Projection receipts retain their scopes. This does not translate the
# installed identity, full financial validator or archive root issuer.
COMPATIBLE_INVENTORY = {
    'edbb026f51c97008ef51067cbed8b2e9ec8d7072f6ca51ec255100cf713e060b':
        '85e205c2c351b456ed8d349ba6b64e5afd26a70a02719c414e590aaf2488e9de',
}
COMPATIBLE_ACCOUNT_CACHE = {
    'c5b71261e72c3904b847d2f77f7e66e9a274fd0cb1c72ecf9b3c1c741218324f':
        '7d4097d625f31714e229fa5ddb39708322edaad5fe23c639ffc69b9cf086b29c',
}
