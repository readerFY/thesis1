from django.core.paginator import Paginator


DEFAULT_PAGE_SIZE = 20


def paginate(request, rows, per_page=DEFAULT_PAGE_SIZE, page_param="page"):
    paginator = Paginator(rows, per_page)
    page_number = request.GET.get(page_param) or request.POST.get(page_param)
    page_obj = paginator.get_page(page_number)
    pagination_params = request.GET.copy()
    pagination_params.pop(page_param, None)
    if page_param != "page":
        pagination_params.pop("page", None)
    return {
        "rows": list(page_obj.object_list),
        "page_obj": page_obj,
        "paginator": paginator,
        "pagination_query": pagination_params.urlencode(),
        "pagination_page_param": page_param,
        "total_rows": paginator.count,
    }


def prefixed_pagination_context(pagination, prefix):
    return {
        f"{prefix}_page_obj": pagination["page_obj"],
        f"{prefix}_paginator": pagination["paginator"],
        f"{prefix}_pagination_query": pagination["pagination_query"],
        f"{prefix}_pagination_page_param": pagination["pagination_page_param"],
        f"{prefix}_total_rows": pagination["total_rows"],
    }
