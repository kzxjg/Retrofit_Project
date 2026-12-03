from django.urls import path
 
from app import views
 
urlpatterns = [
    path("api/health", views.health),
    path("api/form-spec", views.form_spec),
    path("api/recommend", views.recommend),
]
 