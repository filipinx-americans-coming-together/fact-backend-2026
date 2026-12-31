from django.http import JsonResponse


def admin_required_response(request):
    """
    None if the request comes from a logged-in FACTAdmin, otherwise the 403
    to return. Every view that changes shared data (rooms, workshops,
    facilitator accounts) must call this first: hiding a button on the
    website doesn't stop someone from calling the address directly.
    """
    if request.user.groups.filter(name="FACTAdmin").exists():
        return None
    return JsonResponse(
        {"message": "Must be admin to make this request"}, status=403
    )
