export const remaining = (health, damage) =>
    health > damage ? health - damage : 0;
