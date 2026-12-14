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
