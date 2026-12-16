from haystack import indexes
from jsonpath_ng import parse

from .models import Resource
from .search import warn_deprecated
from .search_deprecation import INDEX_PATH
from .utils import http_date_for


class ResourceIndex(indexes.SearchIndex, indexes.Indexable):
    text = indexes.CharField(document=True, use_template=False)
    type_uri = indexes.CharField(use_template=False)
    modified_at = indexes.CharField(use_template=False)
    etag = indexes.CharField(use_template=False)

    def __init__(self):
        warn_deprecated(INDEX_PATH, stacklevel=2)
        super().__init__()

    def get_model(self):
        return Resource

    def prepare(self, obj):
        self.prepared_data = super().prepare(obj)
        self.prepared_data["type_uri"] = obj.resource_type.type_uri
        self.prepared_data["modified_at"] = http_date_for(obj.modified_at)
        self.prepared_data["etag"] = obj.etag
        indexing_policy = self.get_indexing_policy(obj)
        text_policy = indexing_policy.get("text", None)
        # TODO in order to have an indexing policy per ResourceType in Haystack we'd
        # need to have a Model per ResourceType. We *can* figure that out, but, let's
        # figure out one thing at a time. For now, we'll index only the primary document
        # content using the indexing policy, leaving indexing of fields to a later date.
        # self.prepared_data.update({
        #     field: self.apply(policy, obj.content) for field, policy in
        #         indexing_policy.items()
        # })
        if text_policy:
            self.prepared_data["text"] = self.apply(text_policy, obj.content)
        else:
            self.prepared_data["text"] = ""
        return self.prepared_data

    def get_indexing_policy(self, obj):
        if obj.resource_type.indexing_policy is None:
            return {}
        return obj.resource_type.indexing_policy.content

    def apply(self, policy, content):
        ret = None
        if isinstance(policy, list):
            for p in policy:
                ret = self.concat_result(ret, self.apply(p, content))
        else:
            compiled_policy = parse(policy)
            for match in compiled_policy.find(content):
                ret = self.concat_result(ret, match.value)
        return ret

    def concat_result(self, original, addition):
        if original is None:
            return addition
        if original is not None and addition is None:
            return original
        return original + "\n" + addition
