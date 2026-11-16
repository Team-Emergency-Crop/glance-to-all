export interface SelectedArtwork {
  artwork_id?: string | null;
  title?: string | null;
}

/** 화면 표시용 작품 이름. title이 없으면 artwork_id, 둘 다 없으면 "없음". */
export function artworkLabel(artwork: SelectedArtwork | null | undefined): string {
  return artwork?.title || artwork?.artwork_id || "없음";
}

/**
 * 인식 결과 로그를 작품 또는 outcome이 이전과 달라졌을 때만 남기도록 문구를 만든다.
 * 같으면 null, 달라졌으면 로그 문자열을 반환한다.
 */
export function createRecognitionLogger() {
  let last: string | null = null;
  return (artwork: SelectedArtwork | null | undefined, outcome: string | undefined): string | null => {
    const label = artworkLabel(artwork);
    const key = `${artwork?.artwork_id ?? ""}\u0000${label}\u0000${outcome ?? ""}`;
    if (key === last) return null;
    last = key;
    return `인식 결과 · 작품=${label} · ${outcome ?? "결과 없음"}`;
  };
}
