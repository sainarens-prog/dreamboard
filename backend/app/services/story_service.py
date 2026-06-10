# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Service that loads, saves, and deletes stories from Firestore."""

import os
import time
from google.cloud import firestore
from datetime import datetime, date
from typing import Dict, List, Optional
import google.auth
from googleapiclient.discovery import build


class StoryService:

  def __init__(self):
    self.db = firestore.Client(
        project=os.getenv("GCP_PROJECT"), database=os.getenv("FIRESTORE_DB")
    )

  def save_story(self, user_id: str, story: Dict) -> None:
    """
    Saves a story under the given user using its provided 'id'.
    If the story already exists, it will be overwritten.
    """
    is_new = self.get_story(user_id, story.get("id")) is None
    now = datetime.now()
    story_date = now.strftime("%Y-%m-%d %H:%M:%S")
    if is_new:
      story["created_at"] = story_date
      story["updated_at"] = story_date
    else:
      story["updated_at"] = story_date

    story_id = story.get("id")
    doc_ref = (
        self.db.collection("users")
        .document(user_id)
        .collection("stories")
        .document(story_id)
    )
    doc_ref.set(story)

  def get_story(self, user_id: str, story_id: str) -> Optional[Dict]:
    doc_ref = (
        self.db.collection("users")
        .document(user_id)
        .collection("stories")
        .document(story_id)
    )
    doc = doc_ref.get()
    if not doc.exists:
      return None
    data = doc.to_dict()
    return data

  def list_stories(self, user_id: str) -> List[Dict]:
    stories_ref = (
        self.db.collection("users").document(user_id).collection("stories")
    )
    docs = stories_ref.stream()
    return [{**doc.to_dict(), "id": doc.id} for doc in docs]

  def delete_story(self, user_id: str, story_id: str) -> None:
    doc_ref = (
        self.db.collection("users")
        .document(user_id)
        .collection("stories")
        .document(story_id)
    )
    doc_ref.delete()

  def _cleanup_old_drive_files(self, drive_service):
    """Permanently purges trashed and active historical export files owned by this service account to fully restore 15 GB quota."""
    try:
      # 1. Target and permanently purge all trashed files consuming quota
      trashed = drive_service.files().list(pageSize=1000, q="'me' in owners and trashed = true", fields="files(id)").execute()
      for item in trashed.get('files', []):
        try:
          drive_service.files().delete(fileId=item['id']).execute()
        except Exception:
          pass

      # 2. Target and permanently purge all active historical export files
      active = drive_service.files().list(pageSize=1000, q="'me' in owners and trashed = false", fields="files(id)").execute()
      for item in active.get('files', []):
        try:
          drive_service.files().delete(fileId=item['id']).execute()
        except Exception:
          pass
    except Exception as ex:
      import logging
      logging.warning(f"Drive cleanup warning: {ex}")

  def export_to_sheets(self, user_id: str, story_id: str) -> str:
    """Exports a story to Google Sheets."""
    story = self.get_story(user_id, story_id)
    if not story:
      raise ValueError(f"Story not found: {story_id}")
      
    # Authenticate with Google Drive scopes
    scopes = [
        'https://www.googleapis.com/auth/drive',
        'https://www.googleapis.com/auth/cloud-platform'
    ]
    credentials, _ = google.auth.default(scopes=scopes)
    if hasattr(credentials, 'with_scopes'):
      credentials = credentials.with_scopes(scopes)
    if hasattr(credentials, 'with_quota_project') and os.getenv("PROJECT_ID"):
      credentials = credentials.with_quota_project(os.getenv("PROJECT_ID"))
    drive_service = build('drive', 'v3', credentials=credentials)
    sheets_service = build('sheets', 'v4', credentials=credentials)
    
    self._cleanup_old_drive_files(drive_service)
    
    # Create a new spreadsheet via native Drive API
    file_metadata = {
        'name': f"Storyboard Export: {story.get('title', 'Untitled')}",
        'mimeType': 'application/vnd.google-apps.spreadsheet'
    }
    file = drive_service.files().create(body=file_metadata, fields='id').execute()
    spreadsheet_id = file.get('id')
    spreadsheet_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"

    try:
      # Ensure anyone with link can view the generated sheet
      drive_service.permissions().create(
          fileId=spreadsheet_id,
          body={'type': 'anyone', 'role': 'reader'},
          fields='id'
      ).execute()
    except Exception as perm_ex:
      import logging
      logging.warning(f"Failed to set reader permissions on exported sheet: {perm_ex}")
    
    # Prepare rows data
    rows_data = [
        ["Story Title", story.get('title', '')],
        ["Description", story.get('description', '')],
        ["ABCD Adherence", story.get('abcd_adherence', '')],
        [], # Empty row for spacing
        ["Scene #", "Description", "Image Prompt", "Video Prompt", "Generated Image URL", "Generated Video URL"]
    ]
    
    import utils
    
    for i, scene in enumerate(story.get('scenes', [])):
      image_gen = scene.get('imageGenerationSettings', {})
      video_gen = scene.get('videoGenerationSettings', {})
      
      selected_image = image_gen.get('selectedImageForVideo', {})
      selected_video = video_gen.get('selectedVideo', {})
      
      image_url = ""
      if selected_image.get('gcsUri'):
        image_url = utils.get_signed_uri_from_gcs_uri(selected_image.get('gcsUri'))
        
      video_url = ""
      if selected_video.get('gcsUri'):
        video_url = utils.get_signed_uri_from_gcs_uri(selected_video.get('gcsUri'))
        
      rows_data.append([
          str(i + 1),
          scene.get('description', ''),
          scene.get('img_prompt', ''),
          scene.get('video_prompt', ''),
          image_url,
          video_url
      ])
      
    # Update sheet values
    sheets_service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range="Sheet1!A1",
        valueInputOption="USER_ENTERED",
        body={"values": rows_data}
    ).execute()
    
    return spreadsheet_url

  def export_to_pptx(self, user_id: str, story_id: str) -> str:
    """Exports a story presentation deck with embedded actual playable videos to a PowerPoint (.pptx) file."""
    story = self.get_story(user_id, story_id)
    if not story:
      raise ValueError(f"Story not found: {story_id}")

    import os
    import tempfile
    from pptx import Presentation
    from pptx.util import Inches, Pt
    from pptx.dml.color import RGBColor
    from services.storage_service import storage_service
    import utils

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    blank_layout = prs.slide_layouts[6]  # blank layout

    # 1. Create Title Slide
    title_slide = prs.slides.add_slide(blank_layout)
    tx_box = title_slide.shapes.add_textbox(Inches(1.0), Inches(2.0), Inches(11.333), Inches(3.5))
    tf = tx_box.text_frame
    tf.word_wrap = True
    
    p = tf.paragraphs[0]
    p.text = story.get("title", "Cinematic Storyboard Deck")
    p.font.size = Pt(44)
    p.font.bold = True
    p.font.color.rgb = RGBColor(34, 34, 34)

    p2 = tf.add_paragraph()
    p2.text = story.get("description", "")
    p2.font.size = Pt(20)
    p2.font.color.rgb = RGBColor(100, 100, 100)

    # 2. Iterate through Scenes
    scenes = story.get("scenes", [])
    for i, scene in enumerate(scenes):
      slide = prs.slides.add_slide(blank_layout)

      # Text Box for Scene Number & Description
      stx_box = slide.shapes.add_textbox(Inches(0.8), Inches(0.6), Inches(4.5), Inches(6.0))
      stf = stx_box.text_frame
      stf.word_wrap = True

      sp = stf.paragraphs[0]
      sp.text = f"SCENE {i + 1}"
      sp.font.size = Pt(28)
      sp.font.bold = True
      sp.font.color.rgb = RGBColor(0, 102, 204)

      sp2 = stf.add_paragraph()
      sp2.text = "───────────────────"
      sp2.font.size = Pt(14)
      sp2.font.color.rgb = RGBColor(200, 200, 200)

      sp3 = stf.add_paragraph()
      sp3.text = scene.get("description", f"Keyframe sequence for Scene {i + 1}")
      sp3.font.size = Pt(16)
      sp3.font.color.rgb = RGBColor(60, 60, 60)

      # Media Embedding Setup
      video_gcs_uri = ""
      image_gcs_uri = ""

      # Find Video
      video_gen = scene.get("videoGenerationSettings", {})
      gen_videos = video_gen.get("generatedVideos", [])
      if gen_videos and isinstance(gen_videos[0], dict) and gen_videos[0].get("gcsUri"):
        video_gcs_uri = gen_videos[0].get("gcsUri")
      elif video_gen.get("selectedVideo") and isinstance(video_gen.get("selectedVideo"), dict) and video_gen.get("selectedVideo").get("gcsUri"):
        video_gcs_uri = video_gen.get("selectedVideo").get("gcsUri")
      elif scene.get("resultUrl") and (scene.get("resultUrl").endswith(".mp4") or "/videos/" in scene.get("resultUrl")):
        video_gcs_uri = scene.get("resultUrl")
      elif scene.get("generatedVideos") and isinstance(scene.get("generatedVideos"), list) and len(scene.get("generatedVideos")) > 0:
        video_gcs_uri = scene.get("generatedVideos")[0]

      # Find Image (for Poster Frame or standalone picture)
      image_gen = scene.get("imageGenerationSettings", {})
      gen_images = image_gen.get("generatedImages", [])
      if gen_images and isinstance(gen_images[0], dict) and gen_images[0].get("gcsUri"):
        image_gcs_uri = gen_images[0].get("gcsUri")
      elif image_gen.get("selectedImageForVideo") and isinstance(image_gen.get("selectedImageForVideo"), dict) and image_gen.get("selectedImageForVideo").get("gcsUri"):
        image_gcs_uri = image_gen.get("selectedImageForVideo").get("gcsUri")
      elif scene.get("resultUrl") and not (scene.get("resultUrl").endswith(".mp4") or "/videos/" in scene.get("resultUrl")):
        image_gcs_uri = scene.get("resultUrl")
      elif scene.get("generatedImages") and isinstance(scene.get("generatedImages"), list) and len(scene.get("generatedImages")) > 0:
        image_gcs_uri = scene.get("generatedImages")[0]

      # Transform any https storage link to gs:// if needed
      if video_gcs_uri and video_gcs_uri.startswith("https://"):
        video_gcs_uri = utils.get_gcs_uri_from_signed_uri(video_gcs_uri)
      if image_gcs_uri and image_gcs_uri.startswith("https://"):
        image_gcs_uri = utils.get_gcs_uri_from_signed_uri(image_gcs_uri)

      temp_video_path = None
      temp_image_path = None

      try:
        if video_gcs_uri:
          _, temp_video_path = tempfile.mkstemp(suffix=".mp4")
          storage_service.download_file_to_server(temp_video_path, video_gcs_uri)

        if image_gcs_uri:
          _, temp_image_path = tempfile.mkstemp(suffix=".png")
          storage_service.download_file_to_server(temp_image_path, image_gcs_uri)

        # Embed into slide
        has_video = temp_video_path and os.path.exists(temp_video_path) and os.path.getsize(temp_video_path) > 0
        has_image = temp_image_path and os.path.exists(temp_image_path) and os.path.getsize(temp_image_path) > 0

        if has_video and has_image:
          # 1. Add "Reference Image" label and visual asset in middle column
          itx = slide.shapes.add_textbox(Inches(4.2), Inches(1.4), Inches(4.0), Inches(0.5))
          itf = itx.text_frame
          ip = itf.paragraphs[0]
          ip.text = "Reference Image"
          ip.font.size = Pt(14)
          ip.font.bold = True
          ip.font.color.rgb = RGBColor(120, 120, 120)
          
          slide.shapes.add_picture(temp_image_path, left=Inches(4.2), top=Inches(2.0), width=Inches(4.0))

          # 2. Add "Generated Video" label and actual playable movie in right column
          vtx = slide.shapes.add_textbox(Inches(8.6), Inches(1.4), Inches(4.0), Inches(0.5))
          vtf = vtx.text_frame
          vp = vtf.paragraphs[0]
          vp.text = "Generated Video"
          vp.font.size = Pt(14)
          vp.font.bold = True
          vp.font.color.rgb = RGBColor(0, 153, 76)

          slide.shapes.add_movie(temp_video_path, left=Inches(8.6), top=Inches(2.0), width=Inches(4.0), poster_frame_image=temp_image_path)

        elif has_video:
          # Only Video
          vtx = slide.shapes.add_textbox(Inches(6.4), Inches(1.4), Inches(6.0), Inches(0.5))
          vtf = vtx.text_frame
          vp = vtf.paragraphs[0]
          vp.text = "Generated Video"
          vp.font.size = Pt(14)
          vp.font.bold = True
          vp.font.color.rgb = RGBColor(0, 153, 76)

          slide.shapes.add_movie(temp_video_path, left=Inches(6.4), top=Inches(2.0), width=Inches(6.0))

        elif has_image:
          # Only Image (Centered in remaining space)
          itx = slide.shapes.add_textbox(Inches(6.4), Inches(1.4), Inches(6.0), Inches(0.5))
          itf = itx.text_frame
          ip = itf.paragraphs[0]
          ip.text = "Visual Asset"
          ip.font.size = Pt(14)
          ip.font.bold = True
          ip.font.color.rgb = RGBColor(120, 120, 120)

          slide.shapes.add_picture(temp_image_path, left=Inches(6.4), top=Inches(2.0), width=Inches(6.0))
      finally:
        # Clean up temporary downloaded files
        if temp_video_path and os.path.exists(temp_video_path):
          try:
            os.remove(temp_video_path)
          except Exception:
            pass
        if temp_image_path and os.path.exists(temp_image_path):
          try:
            os.remove(temp_image_path)
          except Exception:
            pass

    # Save Presentation to temp .pptx
    _, temp_pptx_path = tempfile.mkstemp(suffix=".pptx")
    try:
      prs.save(temp_pptx_path)

      destination_blob_name = f"dreamboard/{story_id}/exports/storyboard.pptx"
      storage_service.upload_from_filename(temp_pptx_path, destination_blob_name)

      return utils.get_signed_uri_from_gcs_uri(f"gs://{storage_service.bucket_name}/{destination_blob_name}")
    finally:
      if os.path.exists(temp_pptx_path):
        try:
          os.remove(temp_pptx_path)
        except Exception:
          pass

