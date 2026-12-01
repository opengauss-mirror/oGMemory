from contextlib import nullcontext

import pytest


@pytest.mark.parametrize('bad_dimension', [False, True])
def test_legacy_chroma_uses_query_dimension_validation(bad_dimension):
    from providers.vector_index.chroma_index import ChromaVectorIndex
    class LegacyCollection:
        name = 'legacy'
        def count(self):
            return 0
        def query(self, **kwargs):
            if bad_dimension:
                raise ValueError('stored dimension differs')
            return {}
    legacy = LegacyCollection()
    index = object.__new__(ChromaVectorIndex)
    index._locked = nullcontext
    index._collection = legacy
    index._dimension = 3
    if bad_dimension:
        with pytest.raises(ValueError, match='dimension'):
            index.check_migration_target()
    else:
        index.check_migration_target()
